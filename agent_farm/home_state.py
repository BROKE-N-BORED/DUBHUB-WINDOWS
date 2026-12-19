"""The first screen's one backend read. Paper only, plain words.

``get_home_state(source, now=None)`` where source is a Farm, a
sqlite3 connection, or a database path (opened read-only).
Direct indexed SQL and the one allowance in money.py -- no lane
objects, no scans, no network -- so a populated database reads
fast enough for a screen refresh on an 8 GB PC.

Honest by construction, per the recorder video you showed:
real saved price, target, countdown, Yes/No cost and feed
freshness; agreement is labelled agreement, never a win rate;
money adds up (cash + working + vault = worth); a lane that is
paused or stale says so on that lane only. No raw tickers, ids,
table names or jargon in plain fields. Nothing here claims an
edge: finished money is what finished, open worth is depth-walked sell value with exit fees out.
"""
import json
import re
import time

from .money import connect, unified_money
from .plain import age_text, format_time, plain_reason, plain_symbol
from .timeutil import parse_saved_time

LANES = (("kalshi-15m", "Kalshi 15-minute", 180),
         ("kalshi-longer", "Kalshi longer markets", 900),
         ("kalshi-5m", "Kalshi 5-minute", 360),
         ("coins", "Coins", 900),
         ("gaps", "Price gaps", 360),
         ("polymarket", "Polymarket", 900),
         ("kalshi-history", "Kalshi history", 3600),
         ("watcher", "Background watcher", 300))
LANE_PLAIN = {"kalshi": "Kalshi", "shadow-kalshi": "Kalshi",
              "coins": "Coins", "shadow-coins": "Coins",
              "polymarket": "Polymarket", "price_gaps": "Price gaps"}
_TICKER = re.compile(r"\bKX[A-Z0-9][A-Z0-9\-]{4,}\b|\b[a-f0-9]{24,}\b")


def _tables(db):
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(db, tables, table, sql, args=()):
    if table not in tables:
        return []
    cur = db.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _one(db, tables, table, sql, args=()):
    rows = _rows(db, tables, table, sql, args)
    return rows[0] if rows else None


def _count(db, tables, table, where="", args=()):
    r = _one(db, tables, table,
             "SELECT COUNT(*) c FROM %s %s" % (table, where), args)
    return r["c"] if r else 0


def _setting(db, tables, key):
    r = _one(db, tables, "settings",
             "SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else ""


def _json(text, fallback=None):
    try:
        out = json.loads(text or "")
    except Exception:
        return {} if fallback is None else fallback
    return out if isinstance(out, dict) else ({} if fallback is None
                                              else fallback)


def _clean(text, limit=180):
    text = _TICKER.sub("that market", str(text or "")).strip()
    text = re.sub(r"\b(shadow|variant|calibrated|expectancy|"
                  r"correlation|exposure|heartbeat)\b", "",
                  text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" ;,")
    return text[:limit].rstrip() + ("…" if len(text) > limit else "")


def _money(v):
    return "-$%.2f" % abs(v) if (v or 0) < 0 else "$%.2f" % (v or 0)


def _name(db, tables, p):
    r = p.get("row") or {}
    if p["kind"] == "campaign":
        return plain_symbol((p.get("campaign") or {}).get("product"))
    if p["kind"] == "arb":
        if "Yes+No" in str(r.get("direction") or ""):
            return "Bitcoin Yes+No pair"
        return "%s price gap" % plain_symbol(r.get("product"))
    lane = r.get("lane")
    if lane == "polymarket":
        q = _json(r.get("numbers")).get("question")
        return _clean(q, 90) if q else "Polymarket market"
    if lane in ("coins", "shadow-coins"):
        sym = str(r.get("symbol") or "")
        return plain_symbol(sym if "-" in sym else sym + "-USD")
    name = plain_symbol(r.get("symbol"))
    if _TICKER.search(name) or name == str(r.get("symbol")):
        name = "Bitcoin market"
    side = str(r.get("side") or "").title()
    return "%s — %s" % (name, side) if side in ("Yes", "No") else name


def _ends(db, tables, p):
    r = p.get("row") or {}
    if p["kind"] == "campaign":
        return (p.get("campaign") or {}).get("ends")
    if p["kind"] == "pick" and r.get("lane") == "polymarket":
        return _json(r.get("numbers")).get("end_ts")
    symbol = r.get("symbol") or r.get("product")
    for table in ("kalshi_windows", "scout_markets"):
        row = _one(db, tables, table,
                   "SELECT close_ts FROM %s WHERE ticker=?" % table,
                   (symbol,))
        if row and row.get("close_ts"):
            return row["close_ts"]
    return None


def _plan(p):
    r = p.get("row") or {}
    if p["kind"] == "arb":
        return ("Both sides bought together; it pays $1 a pair when "
                "the market ends, whichever side wins."
                if "Yes+No" in str(r.get("direction") or "")
                else "Bought and sold at once; the result is already "
                     "locked in.")
    plan = _json(r.get("plan"))
    if p["kind"] == "campaign":
        c = p.get("campaign") or {}
        params = _json(c.get("params"))
        cfg = params.get("cfg") or {}
        goal, stop = cfg.get("goal_pct"), cfg.get("drawdown_pct")
        bits = ["Sells itself automatically"]
        if goal:
            bits.append("at about +%.1f%%" % goal)
        if stop:
            bits.append("or if it falls about %.1f%%" % stop)
        return " ".join(bits) + ", or at its time limit. No approval needed."
    if r.get("state") == "pending":
        return ("Approved; buys at the next real price that still "
                "passes, or is refused and the money freed.")
    stop, profit = plan.get("stop_loss_dollars"), plan.get("profit_dollars")
    if stop or profit:
        return ("Sells itself automatically if it loses about %s or "
                "gains about %s, otherwise it ends with the market. "
                "No approval needed."
                % (_money(stop or 0), _money(profit or 0)))
    return ("Held to the end of the market under its own plan; "
            "planned sells are automatic.")


def _eyes(db, tables, now):
    snap = _one(db, tables, "kalshi_snapshots",
                "SELECT * FROM kalshi_snapshots WHERE source='live' "
                "ORDER BY ts DESC LIMIT 1") or _one(
        db, tables, "kalshi_snapshots",
        "SELECT * FROM kalshi_snapshots ORDER BY ts DESC LIMIT 1")
    windows = _count(db, tables, "kalshi_windows")
    settled = _rows(db, tables, "kalshi_windows",
                    "SELECT result, COUNT(*) n FROM kalshi_windows "
                    "WHERE result IN ('yes','no') GROUP BY result")
    by = {r["result"]: r["n"] for r in settled}
    total = sum(by.values())
    out = {"windows_recorded": windows, "settled_windows": total,
           "up_pct": round(100.0 * by.get("yes", 0) / total, 1)
           if total else None,
           "up_pct_plain": ("Bitcoin finished up %.1f%% of %d settled "
                            "windows. That is the market, not a win "
                            "rate." % (100.0 * by.get("yes", 0) / total,
                                       total)) if total else
           "No settled windows recorded yet.",
           "history_candles": _count(db, tables,
                                     "kalshi_history_candles"),
           "bitcoin_price": None, "target": None, "distance": None,
           "countdown_seconds": None, "yes_cost_cents": None,
           "no_cost_cents": None, "feeds_live": 0, "feeds_saved": 0, "feeds_total": 3,
           "fresh": False, "last_check": None}
    if not snap:
        return out
    w = _one(db, tables, "kalshi_windows",
             "SELECT * FROM kalshi_windows WHERE ticker=?",
             (snap["ticker"],)) or {}
    feeds = _json(snap.get("feeds_json"), [])
    if isinstance(feeds, dict):
        feeds = list(feeds.values())
    live = sum(1 for f in feeds if isinstance(f, dict)
               and (f.get("price") or f.get("ok"))) if feeds else \
        sum(1 for k in ("coinbase", "kraken", "bitstamp") if snap.get(k))
    price, target = snap.get("standin"), w.get("target")
    out.update(
        bitcoin_price=price, target=target,
        distance=round(price - target, 2)
        if price is not None and target is not None else None,
        countdown_seconds=max(0, int(w["close_ts"] - now))
        if w.get("close_ts") else snap.get("seconds_left"),
        yes_cost_cents=round(snap["yes_ask"] * 100, 1)
        if snap.get("yes_ask") is not None else None,
        no_cost_cents=round(snap["no_ask"] * 100, 1)
        if snap.get("no_ask") is not None else None,
        # Saved feed values are only live while the snapshot is.
        feeds_saved=live,
        feeds_live=live if snap.get("ts") and now - snap["ts"] <= 180 else 0,
        last_check=snap.get("ts"),
        fresh=bool(snap.get("ts") and now - snap["ts"] <= 180))
    return out


def _learning_plain(db, tables):
    active = _rows(db, tables, "learning_adjustments",
                   "SELECT kind, size_factor, extra_edge, train_n, "
                   "oos_n FROM learning_adjustments "
                   "WHERE status='active' AND (COALESCE(extra_edge,0)<>0 "
                   "OR COALESCE(size_factor,1)<>1 OR kind LIKE '%bench%') "
                   "ORDER BY id DESC LIMIT 20")
    outcomes = _count(db, tables, "learning_outcomes",
                      "WHERE state='closed'")
    settled = _count(db, tables, "dynamic_picks",
                     "WHERE state='settled'")
    skipped = 0  # poll rows are not applied learning
    if active:
        kinds = {}
        for r in active:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        words = {"bench": "benched", "decay_bench": "benched",
                 "shrink": "sized smaller",
                 "extra_edge": "needs a better deal",
                 "promote_candidate": "sized a little bigger"}
        return ("Learning changed this: %s. Each change was "
                "checked on later results."
                % ", ".join("%d %s" % (n, words.get(k, k))
                            for k, n in sorted(kinds.items())))
    return ("Learning has not changed a trade setting yet. "
            "%d separate past result(s) are saved; a change needs "
            "enough earlier results confirmed by later ones."
            % outcomes)


def _finished_summary(db, tables):
    """Wins and losses separately, read-only, mirroring money.py's
    finished set: settled picks, unmirrored closed coin campaigns,
    and finished price-gap trades.  Gross wins are never dressed up
    as overall profit."""
    results = [float(r.get("pnl") or 0) for r in _rows(
        db, tables, "dynamic_picks",
        "SELECT pnl FROM dynamic_picks WHERE state='settled'")]
    results += [float(r.get("cash") or 0) + float(r.get("vault") or 0)
                - float(r.get("start_money") or 0) for r in _rows(
        db, tables, "spot_campaigns",
        "SELECT c.cash,c.vault,c.start_money FROM spot_campaigns c "
        "WHERE c.state='CLOSED' AND NOT EXISTS (SELECT 1 FROM "
        "dynamic_picks p WHERE p.lane='coins' AND p.external_id=c.id)")]
    results += [float(r.get("net") or 0) for r in _rows(
        db, tables, "arb_trades",
        "SELECT net FROM arb_trades WHERE state!='OPEN'")]
    wins = [v for v in results if v > 0]
    losses = [v for v in results if v < 0]
    try:
        vault_pct = float(_setting(db, tables, "dyn_vault_pct") or 25)
    except (TypeError, ValueError):
        vault_pct = 25.0
    return {"wins": len(wins), "win_total": round(sum(wins), 4),
            "losses": len(losses), "loss_total": round(sum(losses), 4),
            "even": len(results) - len(wins) - len(losses),
            "net": round(sum(results), 4), "vault_pct": vault_pct}


def _activity(db, tables, now, limit):
    items = []
    for r in _rows(db, tables, "lane_heartbeat",
                   "SELECT * FROM lane_heartbeat"):
        name = dict((k, n) for k, n, _s in LANES).get(r["lane"])
        if name and r.get("last_check"):
            items.append((r["last_check"], "check",
                          "%s checked. %s" % (name,
                                              _clean(r.get("detail"), 130))))
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT * FROM dynamic_picks ORDER BY id DESC LIMIT 14"):
        p = {"kind": "pick", "row": r}
        lane = LANE_PLAIN.get(r["lane"], "Trading")
        if r["state"] == "settled":
            text = "%s finished: %s, %s after fees." % (
                lane, _name(db, tables, p), _money(r.get("pnl") or 0))
            ts = r.get("outcome_ts") or r["created"]
        elif r["state"] == "pending":
            text = ("%s: %s waiting to buy, $0 bought yet, %s set "
                    "aside for it." % (lane, _name(db, tables, p),
                                       _money(r.get("dollars") or 0)))
            ts = r.get("fill_ts") or r["created"]
        elif r["state"] == "open":
            text = "%s: %s, %s in." % (lane, _name(db, tables, p),
                                       _money(r.get("dollars") or 0))
            ts = r.get("fill_ts") or r["created"]
        elif r["state"] == "no_fill":
            text = "%s did not buy %s. %s" % (
                lane, _name(db, tables, p),
                _clean(plain_reason(r.get("reason"), "no_fill"), 110))
            ts = r["created"]
        else:
            text = "%s looked at %s and skipped it. %s" % (
                lane, _name(db, tables, p),
                _clean(plain_reason(r.get("reason")), 110))
            ts = r["created"]
        items.append((ts, "trade", text))
    for r in _rows(db, tables, "arb_trades",
                   "SELECT * FROM arb_trades ORDER BY id DESC LIMIT 4"):
        items.append((r["ts"], "trade",
                      "Price gaps: %s, %s in%s."
                      % (_name(db, tables, {"kind": "arb", "row": r}),
                         _money(r.get("buy_cost") or 0),
                         "" if r["state"] == "OPEN"
                         else ", finished %s" % _money(r.get("net") or 0))))
    for r in _rows(db, tables, "tasks",
                   "SELECT title,status,created,finished FROM tasks "
                   "ORDER BY id DESC LIMIT 6"):
        ts = None
        for v in (r.get("finished"), r.get("created")):
            ts = parse_saved_time(v)
            if ts:
                break
        if ts:
            items.append((ts, "file work", "File work %s: %s."
                          % (r["status"], _clean(r["title"], 100))))
    items = [i for i in items if i[0]]
    items.sort(key=lambda i: -i[0])
    return [{"ts": ts, "time_plain": format_time(ts), "kind": kind,
             "text": _clean(text, 220)}
            for ts, kind, text in items[:limit]]


def _platforms(db, tables, now):
    """Per-platform paper accounts for the screens (v2.4.0):
    each platform's own cash, in-trades and set-aside, from
    money.platform_money. Guarded: any failure reads as no
    platform data, never a broken Home."""
    try:
        from .money import platform_money
        pm = platform_money(db, now)
        if not pm:
            return None
        return {"migrated": pm["migrated"], "rows": pm["platforms"],
                "totals": pm["totals"]}
    except Exception:
        return None


def _refusals(db, tables, now):
    """Why nothing happened, per platform, from the records:
    refused picks in the last day bucketed by the plain cause
    their own saved reasons name (money.refusal_counts)."""
    try:
        from .money import refusal_counts
        return refusal_counts(db, now)
    except Exception:
        return {}


def get_home_state(source, now=None, activity_limit=12):
    """See module docstring. Money keys are None before an amount
    is chosen; everything else still reads honestly."""
    now = time.time() if now is None else now
    db, close_it = connect(source)
    try:
        tables = _tables(db)
        m = unified_money(db, now=now)
        stopped = _setting(db, tables, "farm_stopped") == "1" or \
            _setting(db, tables, "trading_stopped") == "1"
        beats = {r["lane"]: r for r in _rows(
            db, tables, "lane_heartbeat", "SELECT * FROM lane_heartbeat")}
        lanes, errors = [], []
        for key, name, stale_after in LANES:
            b = beats.get(key) or {}
            ts, ok_ts = b.get("last_check"), b.get("last_ok")
            status = str(b.get("status") or "never checked")
            # Running is judged by the last real CHECK, never only
            # by the last good one: a lane that just checked and
            # hit its request budget, a timed pause, or an error
            # does not refresh last_ok, so the old reading called
            # an actively checking app "Not running" (phone,
            # 2026-12-17) -- and the other way, a fresh last_ok
            # hid an error that landed after it.
            recent = bool(ts and now - ts <= stale_after)
            fresh = recent and status != "error"
            # A pause is current only while its saved resume time
            # is still in the future (a 429 pause outlives the
            # last check; an expired pause word does not).
            _pk = ("trading_kalshi_paused_until" if key.startswith("kalshi")
                   else "spot_paused_until" if key in ("coins", "gaps")
                   else None)
            try:
                _until = float(_setting(db, tables, _pk) or 0) if _pk else 0
            except (TypeError, ValueError):
                _until = 0
            if key == "polymarket":
                _r = _one(db, tables, "polymarket_state",
                          "SELECT paused_until FROM polymarket_state "
                          "WHERE id=1") or {}
                _until = float(_r.get("paused_until") or 0)
            pause_live = _until > now
            plain = ("Stopped" if stopped or status == "stopped"
                     else "Not checked yet" if not ts
                     else "Paused, will resume itself" if pause_live
                     else "Behind" if not recent
                     else "Problem" if status == "error"
                     else "Waiting, will check again"
                     if status in ("budget", "gap") or "paus" in status
                     else "Running")
            detail = _clean(b.get("detail"), 160)
            if plain == "Problem" and detail:
                errors.append("%s: %s" % (name, detail))
            lanes.append({"key": key, "name": name, "fresh": fresh,
                          "recent": recent,
                          "status": plain, "last_check": ts,
                          "last_good": ok_ts,
                          "age_seconds": (max(0, int(now - ts))
                                          if ts else None),
                          "detail_plain": detail})
        open_trades = []
        for p in (m or {}).get("positions", []):
            r = p.get("row") or {}
            ends = _ends(db, tables, p)
            open_trades.append({
                "name": _name(db, tables, p),
                "lane": ("Price gaps" if p["kind"] == "arb" else
                         "Coins" if p["kind"] == "campaign" else
                         LANE_PLAIN.get(r.get("lane"), "Trading")),
                "bought": p["bought"],
                "waiting": p.get("waiting") or 0,
                "in_value": p.get("in_value") or 0,
                "committed": p["cost"],
                "worth": p["value"],
                "result": round(p["value"] - p["cost"], 4),
                "ends": ends,
                "ends_plain": ("Ends " + format_time(ends, with_date=True)
                               if ends else "End time not saved"),
                "plan": _plan(p),
                "state_plain": ("Closed, waiting for the result"
                                if p.get("valuation_state")=="closed_waiting"
                                else "Waiting to buy — $0 bought"
                                if p.get("valuation_state")=="waiting" or not p.get("bought")
                                else "Open"),
                "price_known": p["known"],
                "filled": r.get("filled"),
                "remaining": r.get("remaining"),
                "avg_price": r.get("avg_price"),
                "side": r.get("side"), "fee": r.get("fee"),
                "fees": (float((p.get("campaign") or {}).get("fees") or 0)
                         if p["kind"] == "campaign" else
                         float(r.get("buy_fee") or 0)
                         + float(r.get("sell_fee") or 0)
                         if p["kind"] == "arb" else
                         float(r.get("fee") or 0)
                         + float(r.get("exit_fee") or 0)
                         if p.get("bought") else 0.0),
                "raw_lane": ("price_gaps" if p["kind"]=="arb" else "coins" if p["kind"]=="campaign" else r.get("lane")),
                "id": r.get("id"), "kind": p.get("kind"),
                "symbol": r.get("symbol") or r.get("product") or (p.get("campaign") or {}).get("product"),
                "cost": p.get("cost"), "value": p.get("value"),
                "sell_now": p.get("sell_now"), "price_ts": p.get("price_ts"),
                "price_source": p.get("price_source"),
                "price_age_seconds": p.get("price_age_seconds"),
                "stale": p.get("stale"), "executable": p.get("executable"),
                "valuation_state": p.get("valuation_state"),
                "valuation_note": p.get("valuation_note"),
                "quantity": p.get("quantity"), "sellable": p.get("sellable"),
                "unsellable": p.get("unsellable"), "exit_fees": p.get("exit_fees"),
                "best_bid": p.get("best_bid"), "close_ts": p.get("close_ts"),
                "campaign_id": (p.get("campaign") or {}).get("id")})
        jobs = _rows(db, tables, "hive_jobs",
                     "SELECT lead,job,state,started,finished,items "
                     "FROM hive_jobs ORDER BY id DESC LIMIT 8")
        def _grading(job_name):
            low = str(job_name or "").lower()
            return "settled" in low or "shadow-fills" in low
        # Settlement grading is bookkeeping and runs constantly;
        # analysis/decision jobs lead the "working now" words and
        # grading jobs follow, never the other way round.
        running_jobs = (
            [j for j in jobs if j["state"] == "running"
             and not _grading(j["job"])]
            + [j for j in jobs if j["state"] == "running"
               and _grading(j["job"])])
        file_running = _rows(db, tables, "tasks",
                             "SELECT title FROM tasks "
                             "WHERE status='running' LIMIT 5")
        hive_now = {
            "working_now": [_clean("%s: %s" % (j["lead"], j["job"]), 90)
                            for j in running_jobs]
            + [_clean(t["title"], 90) for t in file_running],
            "last_work": (_clean("%s finished %s (%d item%s)"
                                 % (jobs[0]["lead"], jobs[0]["job"],
                                    jobs[0]["items"] or 0,
                                    "" if jobs[0]["items"] == 1 else "s"), 120)
                          if jobs else "No hive work recorded yet."),
            "last_work_ts": jobs[0].get("finished") if jobs else None}
        hive_now["text"] = ("Working now: " + "; ".join(
            hive_now["working_now"]) if hive_now["working_now"]
            else "Between checks. Last work: " + hive_now["last_work"])
        watcher = next((l for l in lanes if l["key"] == "watcher"), {})
        counts = {
            "open_trades": (m or {}).get("open_count",0),
            "waiting_trades": (m or {}).get("waiting_count",0),
            "finished_trades": (m or {}).get("finished_count",0),
            "passed_on": _count(db, tables, "dynamic_picks",
                                "WHERE state='refused'"),
            "could_not_buy": _count(db, tables, "dynamic_picks",
                                    "WHERE state='no_fill'"),
            "skipped": _count(db, tables, "dynamic_picks",
                              "WHERE state IN ('refused','no_fill')"),
            "judged": _count(db, tables, "dynamic_picks"),
            "price_gap_checks": _count(db, tables, "arb_scans"),
            "file_tasks_done": _count(db, tables, "tasks",
                                      "WHERE status='done'"),
            "file_tasks_running": len(file_running),
            "approvals_waiting": _count(
                db, tables, "approvals", "WHERE status='waiting'"),
            "watcher_cycles": _json((beats.get("watcher") or {})
                                    .get("counts_json")).get("cycles"),
            "history_candles": _count(db, tables,
                                      "kalshi_history_candles")}
        # History keeps an hour-long window of its own, so it can
        # never be the lane that proves the app is alive now.
        active = [l for l in lanes if l["recent"]
                  and l["key"] != "kalshi-history"]
        checks = [l["last_check"] for l in lanes if l["last_check"]]
        last_check_ts = max(checks) if checks else None
        return {
            "started_test": m is not None,
            "running": bool(active) and not stopped,
            "last_check_ts": last_check_ts,
            "running_plain": (
                "Emergency Stop is on. Nothing new starts; trades "
                "already in stay watched under their own plans."
                if stopped else
                "Running by itself — last real check %s ago. "
                "Checking: %s." % (
                    age_text(now - last_check_ts),
                    ", ".join(l["name"] for l in active))
                if active else
                "Not running yet. Pick a fake amount once and "
                "everything starts itself." if m is None else
                "No lane has checked recently — last real check "
                "%s ago." % age_text(now - last_check_ts)
                if last_check_ts else
                "No lane has checked yet."),
            "emergency_stop": stopped,
            "lanes": lanes,
            "started": m["started"] if m else None,
            "worth": m["worth"] if m else None,
            "cash": m["cash"] if m else None,
            "working": m["working"] if m else None,
            "waiting": m["waiting"] if m else None,
            "in_trades": m["in_trades"] if m else None,
            "bought": m["bought"] if m else None,
            "committed": m["committed"] if m else None,
            "vault": m["vault"] if m else None,
            "vault_sweeps_on": bool(
                m and _setting(db, tables, "vault_pct_chosen") == "1"
                and float(_setting(db, tables, "dyn_vault_pct")
                          or 0) > 0),
            "vault_chosen": bool(
                m and _setting(db, tables, "vault_pct_chosen")
                == "1"),
            "vault_pct_origin": (
                "joshua" if _setting(db, tables, "vault_pct_origin")
                == "joshua" else "default"),
            "vault_plain": (
                "Set aside by the winning-trades rule, counted "
                "inside worth. It is not overall profit. Sweeps "
                "are %s." % ("on" if _setting(
                    db, tables, "vault_pct_chosen") == "1" else "off")),
            "finished_summary": _finished_summary(db, tables),
            "finished_result": m["finished_result"]
            if m else None,
            "open_result": m["unrealized"] if m else None,
            "fees": m["fees"] if m else None,
            "meaningful_minimum": m["meaningful_minimum"] if m else None,
            "equation": m.get("equation") if m else None,
            "cross_check": m.get("cross_check") if m else None,
            "partial_result": m.get("partial_result") if m else None,
            "reconciliation_mismatch": m.get("reconciliation_mismatch") if m else None,
            "reconciliation_problem": m.get("reconciliation_problem") if m else "",
            "valuation_problems": m.get("valuation_problems") if m else [],
            "valuation_complete": m.get("valuation_complete") if m else True,
            "prices_stale": m.get("prices_stale") if m else False,
            "price_age_seconds": m.get("price_age_seconds") if m else None,
            "closed_waiting_count": m.get("closed_waiting_count",0) if m else 0,
            "lane_finished": m["lane_finished"] if m else {},
            # Per-platform accounts (v2.4.0) and the refusal
            # record, as data paths for the screens: each
            # platform's own balance/set-aside, and why picks
            # were refused today, per platform, in plain causes.
            "platforms": _platforms(db, tables, now),
            "refusals": _refusals(db, tables, now),
            "open_trades": open_trades,
            "recent_activity": _activity(db, tables, now,
                                         activity_limit),
            "hive_now": hive_now, "counts": counts,
            "learning_plain": _learning_plain(db, tables),
            "eyes": _eyes(db, tables, now),
            "errors": errors,
            "needs_you": ("Nothing. Planned sells are automatic."
                          if not counts["approvals_waiting"] else
                          "%d thing(s) waiting for your click."
                          % counts["approvals_waiting"]),
            "ts": now}
    finally:
        if close_it:
            db.close()
