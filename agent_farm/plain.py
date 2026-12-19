"""The few things you needs first, in plain words.

Presentation only. This reads the saved record; it never changes a
trade, a price check, a money limit, or any saved data.
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


from .alerts import urgent_exit_state
from .timeutil import (day_bounds, format_day, format_time,
                       local_date, local_datetime, local_midnight,
                       parse_saved_time, timezone_name)
from .money import unified_money


def money(value):
    if value is None:
        return "Not set up"
    return "-$%.2f" % abs(value) if value < 0 else "$%.2f" % value


def plural(count, word, many=None):
    return "%d %s" % (count, word if count == 1 else (many or word + "s"))



def age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return plural(seconds, "second")
    if seconds < 3600:
        minutes, secs = divmod(seconds, 60)
        return plural(minutes, "minute") + (
            " " + plural(secs, "second") if secs and minutes < 5 else "")
    if seconds < 86400:
        hours, rest = divmod(seconds, 3600)
        minutes = rest // 60
        return plural(hours, "hour") + (
            " " + plural(minutes, "minute") if minutes else "")
    days, rest = divmod(seconds, 86400)
    hours = rest // 3600
    return plural(days, "day") + (" " + plural(hours, "hour") if hours else "")


def freshness_text(ts, now=None, never="Never checked"):
    now = time.time() if now is None else now
    if not ts:
        return never
    return "Checked %s (%s ago)" % (format_time(ts), age_text(now - ts))


def plain_error(what, changed="Nothing changed.",
                next_step="Check the highlighted field and try again."):
    """Every screen error in the same useful order."""
    what = str(what or "That did not work.").strip()
    # Raw Python/network exception names are diagnostics, not help.
    what = re.sub(r"\b(?:ValueError|TypeError|KeyError|RuntimeError|"
                  r"URLError|HTTPError|OSError|Exception):?\s*", "", what)
    what = re.sub(r"unknown url type:.*", "that address is not a web address", what, flags=re.I)
    if what and what[-1] not in ".!?":
        what += "."
    return "%s %s Next: %s" % (what, changed, next_step)


def plain_reason(reason, state=""):
    """Turn a saved check result into one ordinary sentence."""
    raw = str(reason or "")
    text = raw.lower()
    if "shared" in text and ("cap" in text or "left" in text or "limit" in text):
        m = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:left|of room|room)", text)
        if m:
            return ("Only $%.2f of the shared fake-money limit was left."
                    % float(m.group(1)))
        return "The shared fake-money limit was already full."
    if "correlation" in text or "move together" in text:
        return "Too much fake money was already on bets that move together."
    if "exposure" in text or "working at once" in text:
        return "The most fake money allowed in trades at once was already used."
    if "per trade" in text or "one trade" in text and "cap" in text:
        return "It was bigger than the most allowed on one trade."
    if "edge after fees" in text or "below" in text and "bar" in text:
        return "It was not a good enough deal after fees."
    if "spread" in text:
        return "The buy and sell prices were too far apart."
    if "slippage" in text:
        return "The price could move too much before a fake buy."
    if "half-life" in text or "half life" in text:
        return "The good price was not expected to last long enough."
    if state == "no_fill" or "window closed" in text:
        return "The window ended before it could buy."
    if ("below its" in text and "bar" in text) or "not a good enough deal" in text:
        return "It was not a good enough deal after fees."
    if "accuracy check" in text or "calibrated" in text:
        return "Past results did not back it up."
    if "depth" in text or "spread" in text:
        return "There was not enough for sale at a good price."
    if "do not match" in text or "misalign" in text or "different prices" in text:
        return "The shown price and the real prices for sale did not match."
    if "stale" in text or "incomplete" in text or "no order book" in text:
        return "The prices were old or missing."
    if "market state" in text:
        return "The market did not look right."
    if "stopped by you" in text:
        return "New fake trades are turned off."
    if text.startswith("$0:") or "does not justify" in text:
        return "It was not strong enough to risk fake money."
    if "no fair-value" in text:
        return "It did not have enough prices to judge it."
    return "It did not pass the safety checks."


def _result(pnl, finished):
    if not finished:
        return "$0.00"
    if pnl > 0:
        return "Made " + money(pnl)
    if pnl < 0:
        return "Lost " + money(abs(pnl))
    return "$0.00"


def _count(farm, sql, args=()):
    try:
        return farm.one(sql, args)["c"]
    except Exception:
        return 0

def _watching(farm, now):
    fast_coins=_count(farm,"SELECT COUNT(DISTINCT product) c FROM spot_timeframes WHERE granularity<900 AND ts>?",(now-3600,))
    coin15=_count(farm,"SELECT COUNT(DISTINCT product) c FROM spot_timeframes WHERE granularity=900 AND ts>?",(now-3600,))
    coin_long=_count(farm,"SELECT COUNT(DISTINCT product) c FROM spot_scans WHERE ts>?",(now-3600,))
    kfast=_count(farm,"SELECT COUNT(*) c FROM scout_markets WHERE close_ts>? AND close_ts-open_ts<840",(now,))
    klong=_count(farm,"SELECT COUNT(*) c FROM scout_markets WHERE close_ts>? AND close_ts-open_ts>960",(now,))
    main=1 if farm.get_setting("trading_recording")=="1" else 0
    best=None
    try:
        best=farm.one("SELECT symbol,state,edge FROM dynamic_picks WHERE state IN ('open','pending') ORDER BY edge DESC LIMIT 1")
    except Exception: pass
    line=("Watching: Fast %d  •  15 min %d  •  Longer %d."
          % (fast_coins+kfast, main+coin15, klong+coin_long))
    if klong and not kfast:
        line += (" 5-minute Bitcoin is listed, but none is open right now."
                 if _count(farm,"SELECT COUNT(*) c FROM scout_series WHERE ticker='KXBTC5M'")
                 else " Kalshi has no faster Bitcoin market in the saved list.")
    line += (" Best pick now: %s." % best["symbol"] if best else
             " Best pick now: none good enough yet.")
    stale=[]
    try:
        for r in farm.trading.lane_status(now):
            if r.get("stale"): stale.append(r.get("lane"))
    except Exception: pass
    if stale: line += " Not fresh: " + ", ".join(stale) + "."
    return line


def _max_ts(farm, sql, args=()):
    try:
        row = farm.one(sql, args)
        return float(row["ts"]) if row and row.get("ts") else None
    except Exception:
        return None


def _json_value(value, fallback):
    if isinstance(value, (dict, list)):
        return value
    try:
        out = json.loads(value or "")
        return out if isinstance(out, type(fallback)) else fallback
    except Exception:
        return fallback


def _campaign_quantity(row):
    return sum(float(lot.get("qty") or 0)
               for lot in _json_value((row or {}).get("lots"), [])
               if isinstance(lot, dict))


def _gap_check(farm):
    """(time, coin rows, fake trades, best row) for the last
    price-gap coin check. Coins only: the local Kalshi Yes+No
    scan saves to the same table at the same minute, and its
    one-pair net must never pose as the best coin gap. A clearing
    gap wins by dollars; when none clears, the closest wins by
    net share of the money it would have worked, the same way
    the lane itself picks it. The net shown is the saved exact
    dollars after both places' fees, never worked out again."""
    ts = _max_ts(farm, "SELECT MAX(ts) ts FROM arb_scans "
                       "WHERE COALESCE(direction,'') NOT LIKE '%Kalshi%'")
    if not ts:
        return None, [], [], None
    rows = _rows(farm, "SELECT * FROM arb_scans WHERE ts=? "
                       "AND COALESCE(direction,'') NOT LIKE '%Kalshi%'", (ts,))
    trades = _rows(farm, "SELECT * FROM arb_trades WHERE ts=?", (ts,))
    clearing = [r for r in rows if r.get("executable")]

    def share(r):
        worked = float(r.get("quantity") or 0) \
            * float(r.get("buy_vwap") or 0)
        net = float(r.get("net") or 0)
        return (net / worked if worked > 0 else float("-inf"), net)
    best = (max(clearing, key=lambda r: float(r.get("net") or 0))
            if clearing else max(rows, key=share) if rows else None)
    return ts, rows, trades, best


def _gaps_set_up(farm):
    fn = getattr(getattr(farm, "spot", None), "missing", None)
    try:
        return bool(callable(fn)) and not fn(arb=True)
    except Exception:
        return False


def lane_health(farm, now=None):
    """One truth per lane, straight from the database.

    A heartbeat bump for "not due yet" never makes an old price
    fresh: when saved prices exist, their own time wins. One lane
    is never used as the state of the whole farm.
    """
    now = time.time() if now is None else now
    recording = _setting(farm, "trading_recording") == "1"
    stopped = stop_state_plain(farm)["stopped"]
    beats = {r.get("lane"): r for r in _rows(
        farm, "SELECT * FROM lane_heartbeat")}
    try:
        pause = farm.trading.rate_limit_state(now)
    except Exception:
        until = _setting(farm, "trading_kalshi_paused_until", "")
        try:
            until = float(until)
        except Exception:
            until = 0
        pause = {"paused": now < until, "resume_ts": until or None}
    try:
        db_until = float(_setting(farm, "trading_kalshi_paused_until", "") or 0)
    except (TypeError, ValueError):
        db_until = 0
    if db_until > float(pause.get("resume_ts") or 0):
        pause = {"paused": now < db_until, "resume_ts": db_until or None}

    coin_ts = max([x for x in (
        _max_ts(farm, "SELECT MAX(ts) ts FROM spot_scans"),
        _max_ts(farm, "SELECT MAX(last_ts) ts FROM spot_campaigns")) if x],
        default=None)
    if coin_ts is None:
        beat = beats.get("coins") or {}
        if "not due" not in str(beat.get("detail") or "").lower():
            coin_ts = beat.get("last_ok")
    kalshi_ts = max([x for x in (
        _max_ts(farm, "SELECT MAX(ts) ts FROM kalshi_snapshots "
                      "WHERE source='live'"),
        _max_ts(farm, "SELECT MAX(ts) ts FROM scout_snapshots")) if x],
        default=None)
    if kalshi_ts is None:
        seen = [(beats.get(k) or {}).get("last_ok")
                for k in ("kalshi-15m", "kalshi-5m", "kalshi-longer")]
        kalshi_ts = max([x for x in seen if x], default=None)

    campaigns = [r for r in _rows(farm, "SELECT * FROM spot_campaigns")
                 if str(r.get("state") or "").upper() != "CLOSED"]
    waiting_buy = sum(1 for r in campaigns if not _campaign_quantity(r))
    held = len(campaigns) - waiting_buy
    scan_count = 0
    scan_ts = _max_ts(farm, "SELECT MAX(ts) ts FROM spot_scans")
    if scan_ts:
        scan_count = _count(farm, "SELECT COUNT(*) c FROM spot_scans WHERE ts=?",
                            (scan_ts,))
    kalshi_open = _count(
        farm, "SELECT COUNT(*) c FROM dynamic_picks WHERE state='open' "
              "AND lane IN ('kalshi','shadow-kalshi')")
    kalshi_waiting = _count(
        farm, "SELECT COUNT(*) c FROM dynamic_picks WHERE state='pending' "
              "AND lane IN ('kalshi','shadow-kalshi')")
    approvals = _count(farm, "SELECT COUNT(*) c FROM approvals "
                             "WHERE status='waiting'")

    def timed(state, ts, stale_after, extra="", next_seconds=60):
        stale = bool(ts and now - ts > stale_after)
        bits = [state]
        bits.append(("last good price %s (%s ago)"
                     % (format_time(ts), age_text(now - ts))) if ts
                    else "no saved price check yet")
        next_ts = None
        if state.startswith(("running", "on", "watching")) and next_seconds:
            base = ts or now
            next_ts = base + next_seconds
            bits.append("next check due now" if next_ts <= now else
                        "next check about " + format_time(next_ts))
        if extra:
            bits.append(extra)
        return bits, stale, next_ts

    coins_on = _setting(farm, "spot_continuous") == "1" or (
        recording and _setting(farm, "dyn_enabled") == "1" and coin_ts)
    coin_extra = []
    if scan_count:
        coin_extra.append(plural(scan_count, "coin") + " in last full check")
    if waiting_buy:
        coin_extra.append("%d waiting to buy" % waiting_buy)
    if held:
        coin_extra.append("%d holding coins" % held)
    if stopped:
        coin_state = ("watching open coins only" if campaigns
                      else "stopped")
    elif coins_on and coin_ts and now - coin_ts <= 900:
        coin_state = "running"
    elif coins_on and coin_ts:
        coin_state = "stale"
    elif coins_on:
        coin_state = "on, waiting for first check"
    else:
        coin_state = "off"
    bits, coin_stale, coin_next = timed(
        coin_state, coin_ts, 900, " · ".join(coin_extra))

    if stopped:
        kalshi_state = "stopped"
        if pause.get("paused"):
            kalshi_state += ", feed paused until " + format_time(
                pause.get("resume_ts"))
    elif recording and pause.get("paused"):
        kalshi_state = "paused until " + format_time(pause.get("resume_ts"))
    elif recording and kalshi_ts and now - kalshi_ts <= 360:
        kalshi_state = "running"
    elif recording and kalshi_ts:
        kalshi_state = "stale"
    elif recording:
        kalshi_state = "on, waiting for first check"
    else:
        kalshi_state = "off"
    k_extra = []
    if kalshi_open:
        k_extra.append(plural(kalshi_open, "open fake trade"))
    if kalshi_waiting:
        k_extra.append("%d waiting to buy" % kalshi_waiting)
    kbits, kalshi_stale, kalshi_next = timed(
        kalshi_state, kalshi_ts, 360, " · ".join(k_extra))
    if pause.get("paused") and pause.get("resume_ts"):
        kalshi_next = pause["resume_ts"]

    tasks = _rows(farm, "SELECT status, COUNT(*) c FROM tasks GROUP BY status")
    counts = {r["status"]: r["c"] for r in tasks}
    last_task = _rows(farm, "SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    if stopped:
        file_state = "stopped"
    elif counts.get("running"):
        file_state = "running"
    elif counts.get("queued"):
        file_state = "queued"
    else:
        file_state = "ready"
    file_bits = [file_state,
                 "%d running, %d queued, %d done, %d failed, %d stopped"
                 % tuple(counts.get(k, 0) for k in
                         ("running", "queued", "done", "failed", "stopped"))]
    if last_task:
        file_bits.append("last job " + format_time(last_task[0].get("created"),
                                                  with_date=True, with_zone=True))
    # Price gaps are a running lane now: every recording minute,
    # two coins at a time in rotation, judged from the coin rows
    # actually saved -- a heartbeat alone never makes them fresh.
    gap_ts, gap_rows, gap_trades, gap_best = _gap_check(farm)
    gap_set_up = _gaps_set_up(farm)
    gap_stale = bool(gap_ts and now - gap_ts > 360)
    if stopped:
        gap_state = "stopped"
    elif not gap_set_up:
        gap_state = "not set up"
    elif gap_ts and not gap_stale:
        gap_state = "running"
    elif gap_ts:
        gap_state = "stale"
    elif (beats.get("gaps") or {}).get("last_check"):
        gap_state = "on, no coin judged yet"
    else:
        gap_state = "on, waiting for first check"
    gap_bits = [gap_state,
                "automatic every minute, 2 coins at a time in rotation"
                if gap_set_up else
                "save its fake money, slippage and safety margin "
                "and it runs by itself"]
    if gap_ts:
        gap_bits.append("last check %s (%s ago), %s"
                        % (format_time(gap_ts, with_date=True),
                           age_text(now - gap_ts),
                           plural(len(gap_rows), "coin")))
        if gap_best:
            gap_bits.append(
                "best real gap %s, %s: %s after both fees"
                % (gap_best["product"], gap_best["direction"],
                   money(float(gap_best.get("net") or 0))))
        gap_bits.append(
            "%s from that check" % plural(len(gap_trades), "fake trade")
            if gap_trades else
            "a gap cleared, but no fake trade is saved from that check"
            if any(r.get("executable") for r in gap_rows) else
            "nothing cleared, so no fake trade was forced")
    else:
        gap_bits.append("no coin check saved yet")
    gap_bits.append("separate fake money")
    gap_next = ((gap_ts or now) + 60
                if gap_state.startswith(("running", "on")) else None)
    rows = [
        {"key": "coins", "label": "Coins", "state": coin_state,
         "last_ts": coin_ts, "next_ts": coin_next, "stale": coin_stale,
         "line": "Coins: " + " · ".join(bits), "needs_you": 0},
        {"key": "kalshi", "label": "Kalshi", "state": kalshi_state,
         "last_ts": kalshi_ts, "next_ts": kalshi_next,
         "stale": kalshi_stale, "paused": bool(pause.get("paused")),
         "resume_ts": pause.get("resume_ts"),
         "line": "Kalshi: " + " · ".join(kbits), "needs_you": 0},
        {"key": "files", "label": "File work", "state": file_state,
         "last_ts": None, "next_ts": None, "stale": False,
         "line": "File work: " + " · ".join(file_bits),
         "needs_you": approvals},
        {"key": "gaps", "label": "Price gaps", "state": gap_state,
         "last_ts": gap_ts, "next_ts": gap_next, "stale": gap_stale,
         "best": gap_best, "checked": len(gap_rows),
         "trades": len(gap_trades),
         "line": "Price gaps: " + " · ".join(gap_bits), "needs_you": 0},
    ]
    return rows


def _safe_call(fn):
    try:
        return fn()
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


# The same deployable-room threshold picks.farm_full_status uses.
_CAP_ROOM_THRESHOLD = 10.0


def _cap_status(farm, now):
    """Current cap room from the one authority, for every status line.

    ``picks.farm_full_status`` already pairs the effective limits
    (dynamic test bounds when they are on, never the old typed
    numbers underneath them) with ``money_truth`` deployable money.
    Its ``full`` flag also requires a qualified-waiting list, which
    heartbeat and idle-cash callers do not have, so the room it
    reports -- not saved refusal words and not a second cap worked
    out here -- decides whether cash is cap-blocked. Without this,
    the heartbeat could say "not cap-blocked" beside an idle reason
    claiming the limits were full.
    """
    status = dict(farm.trading.picks.farm_full_status(now))
    room = status.get("room")
    room = None if room is None else float(room)
    status["room"] = room
    status["cap_blocked"] = bool(
        room is not None and room < _CAP_ROOM_THRESHOLD)
    if status["cap_blocked"] and not status.get("full"):
        status["full"] = True
        status["text"] = ("Farm full: %s of deployable room left "
                          "under the current limits." % money(room))
    return status


def heartbeat_from_db(farm, now=None):
    """The status export. It is built from the same database rows
    as the window, so a file can never tell a second story."""
    now = time.time() if now is None else now
    lanes = lane_health(farm, now)
    return {
        "generated_ts": now,
        "generated": local_datetime(now).isoformat(),
        "timezone": timezone_name(now),
        "source": "database",
        "lanes": lanes,
        "line": " · ".join(r["line"] for r in lanes),
        "books": books_table(farm, now),
        "approvals_waiting": _count(
            farm, "SELECT COUNT(*) c FROM approvals WHERE status='waiting'"),
        "money_truth": _safe_call(lambda: farm.trading.picks.money_truth(now)),
        "farm_full": _safe_call(lambda: _cap_status(farm, now)),
        "data_health": _safe_call(lambda: __import__(
            "agent_farm.records", fromlist=["RecordsKeeper"]
            ).RecordsKeeper(farm).data_health(now)),
        "money_board": _safe_call(lambda: farm.money_board_data(now)["headline"]),
    }


COIN_NAMES = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana",
              "XRP": "XRP", "DOGE": "Dogecoin", "ADA": "Cardano",
              "AVAX": "Avalanche", "LINK": "Chainlink", "LTC": "Litecoin",
              "BCH": "Bitcoin Cash"}


def plain_symbol(symbol):
    raw = str(symbol or "Trade")
    coin = raw.upper().split("-")[0]
    if raw.upper().endswith("-USD") and coin in COIN_NAMES:
        return "%s (%s)" % (COIN_NAMES[coin], coin)
    if "BTC" in raw.upper():
        if "15M" in raw.upper() or "15" in raw:
            return "Bitcoin 15-minute"
        if "5M" in raw.upper():
            return "Bitcoin 5-minute"
        return "Bitcoin market"
    return raw


def _unified(farm, now=None):
    """The one executable money read; adapters never revalue."""
    try:
        lock = getattr(farm, "lock", None)
        if lock is not None:
            with lock:
                return unified_money(farm.db, now=now)
        return unified_money(farm.db, now=now)
    except Exception:
        return None


def _position_maps(m):
    by_pick, by_campaign, by_arb = {}, {}, {}
    for p in (m or {}).get("positions") or []:
        if p.get("kind") == "campaign":
            c = p.get("campaign") or {}
            if c.get("id") is not None:
                by_campaign[c["id"]] = p
            for r in p.get("rows") or []:
                by_pick[r.get("id")] = p
        elif p.get("kind") == "arb":
            by_arb[(p.get("row") or {}).get("id")] = p
        else:
            by_pick[(p.get("row") or {}).get("id")] = p
    return by_pick, by_campaign, by_arb


def _position_detail(p, now):
    if not p:
        return "Sell-now value is unknown; no unified position was saved."
    note = p.get("valuation_note") or ""
    ts, age = p.get("price_ts"), p.get("price_age_seconds")
    when = ""
    if ts is not None:
        when = " Price %s" % format_time(ts)
        if age is not None:
            when += " (%s old%s)" % (age_text(age), ", stale" if p.get("stale") else "")
        when += "."
    if p.get("valuation_state") == "waiting":
        return "Waiting to buy · %s set aside · $0 bought yet." % money(p.get("waiting") or 0)
    if p.get("valuation_state") == "closed_waiting":
        return "Closed, waiting for the result · carried at %s, not a live sell value. %s%s" % (money(p.get("value") or 0), note, when)
    if not p.get("known"):
        return "Sell-now value unknown · carried at money in %s. %s%s" % (money(p.get("value") or 0), note, when)
    return "Sell-now %s from %s. %s%s" % (money(p.get("sell_now") if p.get("sell_now") is not None else p.get("value") or 0), p.get("price_source") or "saved orderbook", note, when)


def campaign_plain(row, now=None, position=None):
    now = time.time() if now is None else now
    lots = _json_value((row or {}).get("lots"), [])
    qty = _campaign_quantity(row)
    price = row.get("last_price")
    cash = float(row.get("cash") or 0)
    vault = float(row.get("vault") or 0)
    # Held coins are valued only by money.unified_money's depth
    # walk.  A ticker/last price here would be a second story.
    value = (float(position["value"]) if position is not None
             else None if qty and str(row.get("state") or "").upper() != "CLOSED"
             else cash + vault)
    checked = ("last price %s (%s ago)"
               % (format_time(row.get("last_ts")),
                  age_text(now - row["last_ts"]))
               if row.get("last_ts") else "no saved price time")
    if str(row.get("state") or "").upper() == "CLOSED":
        detail = ("Finished · %s back · %s fees · %s"
                  % (money(cash + vault), money(row.get("fees") or 0), checked))
        state = "finished"
    elif not qty:
        levels = [float(x["level"]) for x in lots
                  if isinstance(x, dict) and x.get("level") and not x.get("qty")]
        first = max(levels) if levels else None
        bits = ["Waiting to buy", "%s reserved" % money(cash),
                "nothing bought yet"]
        if first:
            bits.append("first buy level $%.2f" % first)
        if price:
            bits.append("last saved price $%.2f" % float(price))
            if first:
                bits.append("price is %.2f%% %s the buy level"
                            % (abs(float(price) - first) / float(price) * 100,
                               "above" if float(price) >= first else "below"))
        bits.append(checked)
        detail, state = " · ".join(bits), "waiting to buy"
    else:
        detail = ("Holding %.8g coins · %s cash left · %s · %s fees"
                  % (qty, money(cash), _position_detail(position, now),
                     money(row.get("fees") or 0)))
        state = "open"
    return {"state": state, "detail": detail, "quantity": qty,
            "value": None if value is None else round(value, 6),
            "reserved": float(position.get("waiting") or 0) if position else (cash if not qty else 0.0),
            "last_price": price, "last_ts": row.get("last_ts")}


def mark_to_market(farm, now=None, unified=None):
    """Adapter over money.unified_money positions, never a mark.

    Unknown executable values stay carried at money in in the one
    worth equation and are flagged incomplete; they are not dropped
    (which would make another total) and never best-bid guessed.
    """
    now = time.time() if now is None else now
    m = unified if unified is not None else _unified(farm, now)
    if not m:
        return {"rows": [], "unknown": 0, "complete": True, "value": 0.0,
                "cost": 0.0, "unrealized": 0.0, "source": "unified_money",
                "worth": None, "problems": []}
    rows=[]
    for p in m.get("positions") or []:
        r=p.get("row") or {}; c=p.get("campaign") or {}
        label=plain_symbol(c.get("product") or r.get("symbol") or r.get("product"))
        rows.append({"label":label,"value":round(float(p.get("value") or 0),6),
          "cost":round(float(p.get("cost") or 0),6),
          "unrealized":round(float(p.get("value") or 0)-float(p.get("cost") or 0),6),
          "ts":p.get("price_ts"),"known":bool(p.get("known")),
          "detail":_position_detail(p,now),"kind":p.get("kind"),
          "pick_id":r.get("id") if p.get("kind")!="arb" else None,
          "lane":("price_gaps" if p.get("kind")=="arb" else "coins" if p.get("kind")=="campaign" else r.get("lane")),
          "bought":p.get("bought"),"waiting":p.get("waiting"),
          "in_value":p.get("in_value"),"sell_now":p.get("sell_now"),
          "price_source":p.get("price_source"),"price_age_seconds":p.get("price_age_seconds"),
          "stale":p.get("stale"),"valuation_state":p.get("valuation_state"),
          "valuation_note":p.get("valuation_note"),"sellable":p.get("sellable"),
          "unsellable":p.get("unsellable"),"exit_fees":p.get("exit_fees")})
    unknown=sum(1 for p in m.get("positions") or [] if float(p.get("bought") or 0)>0 and not p.get("known"))
    return {"rows":rows,"unknown":unknown,"complete":bool(m.get("valuation_complete")),
      "value":round(float(m.get("working") or 0),6),"cost":round(float(m.get("committed") or 0),6),
      "unrealized":round(float(m.get("unrealized") or 0),6),"source":"unified_money",
      "worth":m.get("worth"),"problems":m.get("valuation_problems") or [],
      "price_age_seconds":m.get("price_age_seconds"),"prices_stale":m.get("prices_stale")}


def _accepts_one(fn):
    try:
        import inspect
        return bool([p for p in inspect.signature(fn).parameters.values()
                     if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)])
    except Exception:
        return False


def _plain_cap(name):
    low = str(name or "").lower()
    if "shared" in low or "correlation" in low:
        return "the limit on bets that move together"
    if "per-trade" in low or "per trade" in low:
        return "the most allowed on one trade"
    if "exposure" in low or "budget" in low or "most-in" in low:
        return "the most allowed in trades at once"
    if "cash" in low or "spot" in low:
        return "the free fake cash left"
    if "depth" in low or "volume" in low or "liquidity" in low:
        return "how much was really for sale"
    if "coin" in low or "campaign" in low:
        return "the saved money for one coin"
    if "loss" in low or "drawdown" in low:
        return "the loss limit"
    return str(name)


def _first_number(*values):
    for value in values:
        try:
            if value is not None and value != "":
                return float(value)
        except (TypeError, ValueError):
            pass
    return None


def strategy_plain(pick=None, campaign=None, sizing=None):
    """Target, expected dollars a day and time, simple first.

    New trading-engine fields are read when present. Expected
    dollars are never invented from a target, and a target is
    never called a promise.
    """
    pick, campaign, sizing = pick or {}, campaign or {}, sizing or {}
    numbers = _json_value(pick.get("numbers"), {})
    plan = _json_value(pick.get("plan"), {})
    params = _json_value(campaign.get("params"), {})
    sources = [pick, numbers, plan, sizing, params]
    def find(*keys):
        return _first_number(*[s.get(k) for s in sources for k in keys
                               if isinstance(s, dict)])
    target = find("target_dollars", "target_profit_dollars",
                  "profit_dollars", "goal_dollars")
    worst = find("worst_dollars", "stop_loss_dollars", "max_loss",
                 "worst_loss_if_no_exit")
    expected_day = find("expected_dollars_per_day", "expected_per_day",
                        "expected_daily_dollars", "ev_per_day",
                        "expected_value_per_day")
    seconds = find("expected_seconds", "cycle_seconds", "horizon_seconds",
                   "time_tied_up_seconds", "timeframe_seconds")
    if seconds is None and campaign.get("ends") and campaign.get("started"):
        seconds = float(campaign["ends"]) - float(campaign["started"])
    if seconds is None and plan.get("campaign_days"):
        seconds = float(plan["campaign_days"]) * 86400
    symbol = campaign.get("product") or pick.get("symbol") or "Trade"
    raw_strategy = str(campaign.get("strategy") or numbers.get("strategy")
                       or pick.get("rule") or "")
    if "GRID" in raw_strategy.upper():
        how = "buy dips in steps and sell rises"
    elif "TREND" in raw_strategy.upper():
        how = "buy a pullback in an uptrend"
    elif campaign:
        how = "coin trade with its own buy and exit levels"
    elif "kalshi" in str(pick.get("lane") or "").lower() or pick:
        how = "yes or no on where Bitcoin finishes"
    else:
        how = "saved fake-money trade"
    time_text = age_text(seconds) if seconds else "time not saved yet"
    pace = ("minutes" if seconds and seconds <= 5400 else
            "hours, not days" if seconds and seconds <= 86400 else
            time_text)
    bits = ["%s, %s" % (plain_symbol(symbol), pace), how]
    if target is not None:
        bits.append("target %s (a target, not a promise)" % money(target))
    else:
        bits.append("target dollars not saved yet")
    if expected_day is not None:
        bits.append("expected %s a day after fees (an estimate, not a promise)"
                    % money(expected_day))
    else:
        bits.append("expected dollars a day not saved yet")
    bits.append("time tied up %s" % time_text)
    if worst is not None:
        bits.append("worst planned loss %s" % money(abs(worst)))
    tiny = bool((expected_day is not None and expected_day < 1)
                or (target is not None and target <= 2
                    and seconds and seconds >= 172800))
    if tiny:
        bits.append("TINY TARGET: this is not a meaningful money-making plan")
    return {"target": target, "expected_per_day": expected_day,
            "seconds": seconds, "worst": worst, "tiny": tiny,
            "line": " · ".join(bits)}


def sizing_plain(pick=None, campaign=None, sizing=None):
    pick, campaign, sizing = pick or {}, campaign or {}, sizing or {}
    assigned = float(pick.get("dollars") or campaign.get("start_money") or 0)
    caps = sizing.get("caps") or pick.get("caps") or []
    if isinstance(caps, str):
        caps = [x.strip() for x in caps.split(",") if x.strip()]
    bought = reserved = None
    extra = ""
    if campaign:
        lots = _json_value(campaign.get("lots"), [])
        bought = sum(float(x.get("cost") or 0) for x in lots
                     if isinstance(x, dict) and x.get("qty"))
        reserved = max(0.0, assigned - bought)
        hit = sum(1 for x in lots if isinstance(x, dict) and x.get("qty"))
        extra = (" Only %s is bought because %d of %d buy levels have hit; "
                 "%s of its assigned money is still waiting."
                 % (money(bought), hit, len(lots), money(reserved))
                 if lots else "")
    elif pick.get("filled"):
        filled = float(pick.get("filled") or 0)
        left = filled if pick.get("remaining") is None else float(pick["remaining"])
        bought = ((filled * float(pick.get("avg_price") or 0)
                   + float(pick.get("fee") or 0)) * left / filled
                  if filled else assigned)
        reserved = max(0.0, assigned - bought)
    elif pick:
        bought, reserved = 0.0, assigned
    desired = _first_number(sizing.get("desired"), sizing.get("desired_dollars"),
                            sizing.get("raw"), sizing.get("raw_dollars"))
    why = ("Size: %s assigned%s. %s%s"
           % (money(assigned),
              " from %s wanted" % money(desired) if desired is not None else "",
              "Limited by " + ", ".join(_plain_cap(x) for x in caps) + "."
              if caps else
              "No saved limit cut it; the size came from how good it "
              "looked after fees, past results and how much was for sale.",
              extra))
    return {"assigned": assigned, "bought": bought, "reserved": reserved,
            "caps": caps, "line": why}


def money_use(farm, now=None, unified=None):
    """Bought/waiting/cash from the one unified read."""
    now = time.time() if now is None else now
    m = unified if unified is not None else _unified(farm, now)
    if not m:
        return {"bought":0.0,"reserved":0.0,"waiting":0.0,"free":None,"set_aside":None,"committed":0.0}
    return {"bought":round(float(m.get("bought") or 0),6),
            "reserved":round(float(m.get("waiting") or 0),6),
            "waiting":round(float(m.get("waiting") or 0),6),
            "free":m.get("cash"),"set_aside":m.get("vault"),
            "committed":m.get("committed"),"worth":m.get("worth")}


def idle_cash_reason(farm, now=None):
    now = time.time() if now is None else now
    use = money_use(farm, now)
    health = {r["key"]: r for r in lane_health(farm, now)}
    if stop_state_plain(farm)["stopped"]:
        return "Cash is idle because Emergency Stop is on."
    recent = [r for r in _rows(farm, "SELECT * FROM dynamic_picks "
                                     "ORDER BY id DESC LIMIT 80")
              if r.get("state") == "refused"]
    cap_words = ("cap", "room left", "budget", "exposure", "shared",
                 "most-in-trades", "no room")
    capped = [r for r in recent if any(
        w in str(r.get("reason") or "").lower() for w in cap_words)]
    # Current room only, from farm_full_status (effective limits
    # plus money_truth). The old typed settings underneath dynamic
    # bounds, and the words of a saved refusal, never decide this.
    try:
        cap = _cap_status(farm, now)
    except Exception:
        cap = {}
    room = cap.get("room")
    if cap.get("cap_blocked"):
        return ("Cash is blocked, not unwanted: only %s of actual "
                "cash is left. %s is free, "
                "but only %s is actually bought."
                % (money(room),
                   money(cap.get("cash") if cap.get("cash") is not None
                         else use["free"]),
                   money(cap.get("bought") if cap.get("bought") is not None
                         else use["bought"])))
    # Unconfirmed by current room, a limit refusal is history, not
    # the reason cash is idle now.
    recent = [r for r in recent if r not in capped]
    if health["coins"]["state"] == "off" and health["kalshi"]["state"] == "off":
        return "Cash is idle because trading is off."
    if health["kalshi"].get("paused") and health["coins"]["state"] in ("off", "stale"):
        return "Cash is idle because the price feeds are paused or stale."
    if capped and room is not None:
        return ("Free cash is not cap-blocked: %s of actual cash "
                "is left, so a saved old limit "
                "refusal does not explain it now.%s"
                % (money(room),
                   " Last other reason: "
                   + plain_reason(recent[0].get("reason")) if recent
                   else " No other saved pick explains the free cash yet."))
    if use["reserved"] and not recent:
        return ("Reserved cash is set aside for open or waiting trades; "
                "free cash has no saved pick yet.")
    if recent:
        return ("Free cash is idle because nothing recent was good enough "
                "after fees and safety checks. Last reason: "
                + plain_reason(recent[0].get("reason")))
    return "No saved pick explains the free cash yet."


def books_table(farm, now=None):
    """One allowance row plus non-addable record rows.

    Only main has worth_now. Coins/gaps are records inside that same
    allowance, so they deliberately carry no started/free/worth
    number a reader could add again.
    """
    now = time.time() if now is None else now
    rows=[]; picks=_rows(farm,"SELECT * FROM dynamic_picks")
    m=_unified(farm,now)
    if m:
        refused=sum(1 for r in picks if r.get("state")=="refused")
        no_fill=sum(1 for r in picks if r.get("state")=="no_fill")
        problem=m.get("reconciliation_problem") or ""
        unknown=sum(1 for p in m.get("positions") or [] if float(p.get("bought") or 0)>0 and not p.get("known"))
        rows.append({"key":"main","label":"Main fake-money test",
          "started":m["started"],"now":round(m["started"]+m["finished_result"]+m.get("partial_result",0),6),
          "worth_now":None if problem else m["worth"],"worth":None if problem else m["worth"],
          "free":m["cash"],"cash":m["cash"],"reserved":m["waiting"],"waiting":m["waiting"],
          "bought":m["bought"],"committed":m["committed"],"deployable":m["committed"],
          "in_trades":m["in_trades"],"working":m["working"],
          "idle_reason":idle_cash_reason(farm,now),"set_aside":m["vault"],"vault":m["vault"],
          "finished_result":m["finished_result"],"finished":m.get("finished_count",0),
          "skipped_safety":refused,"could_not_buy":no_fill,"unrealized":m["unrealized"],
          "fees":m.get("fees"),"equation":m.get("equation"),"cross_check":m.get("cross_check"),
          "valuation_complete":m.get("valuation_complete"),"valuation_problems":m.get("valuation_problems") or [],
          "reconciliation_problem":problem,"price_age_seconds":m.get("price_age_seconds"),
          "prices_stale":m.get("prices_stale"),"closed_waiting_count":m.get("closed_waiting_count",0),
          "note":("Cash + waiting to buy + actually in trades + set aside = worth. "
                  "Bought is money in, never extra money on top of the assigned total; "
                  "waiting has bought $0 yet. %s skipped for safety, %s could not buy.%s%s"
                  % (refused,no_fill,
                     " "+problem if problem else "",
                     " %s has no executable book and is carried at money in." % plural(unknown,"open trade") if unknown else " Open value is depth-walked with exit fees out."))})
    try: cfg=farm.spot.settings()
    except Exception: cfg={}
    campaigns=_rows(farm,"SELECT * FROM spot_campaigns")
    positions=(m or {}).get("positions") or []
    if campaigns:
        closed=[r for r in campaigns if str(r.get("state") or "").upper()=="CLOSED"]
        finished=sum(float(r.get("cash") or 0)+float(r.get("vault") or 0)-float(r.get("start_money") or 0) for r in closed)
        cps=[p for p in positions if p.get("kind")=="campaign"]
        rows.append({"key":"coins","label":"Coins (same allowance)","started":None,"now":None,
          "worth_now":None,"free":None,"reserved":round(sum(float(p.get("waiting") or 0) for p in cps),6),
          "waiting":round(sum(float(p.get("waiting") or 0) for p in cps),6),
          "bought":round(sum(float(p.get("bought") or 0) for p in cps),6),"set_aside":None,
          "finished_result":round(finished,6),"finished":len(closed),
          "note":"Coin records only, inside the one allowance above. No second worth; never add this row to it."})
    arb=_rows(farm,"SELECT * FROM arb_trades")
    checks=_count(farm,"SELECT COUNT(*) c FROM arb_scans")
    if arb or checks:
        done=[r for r in arb if r.get("state")!="OPEN"]
        aps=[p for p in positions if p.get("kind")=="arb"]
        rows.append({"key":"gaps","label":"Price gaps (same allowance)","started":None,"now":None,
          "worth_now":None,"free":None,"reserved":0.0,"waiting":0.0,
          "bought":round(sum(float(p.get("bought") or 0) for p in aps),6),"set_aside":None,
          "finished_result":round(sum(float(r.get("net") or 0) for r in done),6),"finished":len(done),
          "note":("Price-gap records only, inside the one allowance above; no separate pot or second worth. "
                  "%s, %s finished; a check is not a trade." % (plural(checks,"saved check"),plural(len(done),"fake trade")))})
    try:
        older = farm.trading.balance()
    except Exception:
        older = {}
    paper = _rows(farm, "SELECT * FROM kalshi_paper")
    if older.get("starting") is not None or paper:
        rows.append({"key": "older", "label": "Retired older Kalshi records",
                     "started": older.get("starting"),
                     "now": (None if older.get("starting") is None else
                             round(float(older["starting"])
                                   + float(older.get("pnl") or 0), 6)),
                     "worth_now": None, "free": older.get("available"),
                     "reserved": 0.0, "bought": older.get("committed"),
                     "set_aside": older.get("vault"),
                     "finished_result": (older.get("pnl") if older.get("pnl") else round(sum(float(r.get("pnl") or 0) for r in paper if r.get("state") != "open"), 6)),
                     "finished": sum(1 for r in paper if r.get("state") != "open"),
                     "note": "Records kept; that cash is retired and not spendable."})
    income = _rows(farm, "SELECT * FROM income")
    rows.append({"key": "income", "label": "Real income recorded",
                 "started": None,
                 "now": round(sum(float(r.get("amount") or 0) for r in income), 6),
                 "worth_now": None, "free": None, "reserved": None,
                 "set_aside": None,
                 "finished_result": round(sum(float(r.get("amount") or 0)
                                              for r in income), 6),
                 "finished": len(income),
                 "note": "Real money only. Fake money never counts here."})
    return rows


def period_results(farm, now=None):
    now = time.time() if now is None else now
    local = local_datetime(now)
    # Midnights built from the bare date: replacing the hour on an
    # aware "now" keeps today's fixed offset and lands an hour off
    # on a daylight-saving day.
    today = local.date()
    starts = {
        "today": local_midnight(today),
        "week": local_midnight(today - timedelta(days=today.weekday())),
        "month": local_midnight(today.replace(day=1)),
    }
    settled = [r for r in _rows(farm, "SELECT * FROM dynamic_picks")
               if r.get("state") == "settled"]
    out = {}
    for key, start in starts.items():
        chosen = [r for r in settled
                  if (r.get("outcome_ts") or r.get("created") or 0)
                  >= start.timestamp()]
        out[key] = {"result": round(sum(float(r.get("pnl") or 0)
                                        for r in chosen), 6),
                    "finished": len(chosen)}
    return out


def my_trades(farm, now=None, limit=300):
    """Open, waiting, finished and skipped, plain name and time first."""
    now = time.time() if now is None else now
    campaigns = {r["id"]: r for r in _rows(farm, "SELECT * FROM spot_campaigns")}
    sizing_rows = {}
    for r in _rows(farm, "SELECT * FROM dynamic_roles WHERE role LIKE 'Sizing%' "
                         "ORDER BY id"):
        sizing_rows[r.get("pick_id")] = _json_value(r.get("numbers"), {})
    out, mirrored = [], set()
    _by_pick, _by_campaign, _by_arb = _position_maps(_unified(farm, now))
    for r in _rows(farm, "SELECT * FROM dynamic_picks ORDER BY id DESC"):
        campaign = campaigns.get(r.get("external_id")) if r.get("lane") == "coins" else None
        if campaign:
            mirrored.add(campaign["id"])
        ts = r.get("outcome_ts") or r.get("fill_ts") or r.get("created")
        if campaign and r.get("state") in ("open", "pending"):
            plain = campaign_plain(campaign, now, _by_campaign.get(campaign["id"]))
            category, detail = plain["state"], plain["detail"]
        elif r.get("state") == "settled":
            category = "finished"
            detail = ("%s after fees · %s fake money used"
                      % (_result(float(r.get("pnl") or 0), 1),
                         money(r.get("dollars") or 0)))
        elif r.get("state") == "no_fill":
            category, detail = "could not buy", plain_reason(
                r.get("reason"), "no_fill")
        elif r.get("state") == "refused":
            category, detail = "skipped for safety", plain_reason(r.get("reason"))
        elif r.get("state") == "pending" or not r.get("filled"):
            category = "waiting to buy"
            detail = ("%s reserved · nothing bought yet"
                      % money(r.get("dollars") or 0))
        else:
            category = "open"
            detail = ("%s · %s fake money used · most it can lose %s"
                      % (str(r.get("side") or "").title() or "Bought",
                         money(r.get("dollars") or 0),
                         money(r.get("max_loss") or 0)))
        strategy = strategy_plain(r, campaign, sizing_rows.get(r["id"]))
        size = sizing_plain(r, campaign, sizing_rows.get(r["id"]))
        if category in ("open", "waiting to buy"):
            detail = strategy["line"] + " | " + detail + " | " + size["line"]
        elif category == "skipped for safety" and r.get("dollars"):
            detail += " | " + size["line"]
        out.append({"id": r["id"], "source": "pick", "category": category,
                    "strategy": strategy, "sizing": size,
                    "label": plain_symbol(r.get("symbol")), "raw": r.get("symbol"),
                    "lane": _trade_lane(r), "ts": ts,
                    "when": format_time(ts, with_date=True),
                    "detail": detail, "reason": r.get("reason") or "",
                    "pnl": r.get("pnl"), "state": r.get("state")})
    for r in _rows(farm, "SELECT * FROM spot_campaigns ORDER BY id DESC"):
        if r["id"] in mirrored:
            continue
        plain = campaign_plain(r, now, _by_campaign.get(r["id"]))
        out.append({"id": r["id"], "source": "campaign",
                    "category": plain["state"],
                    "label": plain_symbol(r.get("product")), "raw": r.get("product"),
                    "lane": "coins", "ts": r.get("last_ts") or r.get("started"),
                    "when": format_time(r.get("last_ts") or r.get("started"),
                                        with_date=True),
                    "detail": (strategy_plain({}, r)["line"] + " | " +
                               plain["detail"] + " | " + sizing_plain({}, r)["line"]
                               if plain["state"] in ("open", "waiting to buy")
                               else plain["detail"]),
                    "strategy": strategy_plain({}, r),
                    "sizing": sizing_plain({}, r),
                    "reason": r.get("close_reason") or "",
                    "pnl": r.get("realized"), "state": r.get("state")})
    for r in _rows(farm, "SELECT * FROM kalshi_paper ORDER BY id DESC"):
        ts = r.get("exit_ts") or r.get("entry_ts")
        out.append({"id": r["id"], "source": "older",
                    "category": "open" if r.get("state") == "open" else "finished",
                    "label": plain_symbol(r.get("ticker")) + " (older test)",
                    "raw": r.get("ticker"), "lane": "kalshi-15m", "ts": ts,
                    "when": format_time(ts, with_date=True),
                    "detail": ("%s · %s" % (str(r.get("side") or "").title(),
                                            _result(float(r.get("pnl") or 0), 1)
                                            if r.get("state") != "open"
                                            else "still open")),
                    "reason": r.get("reason") or "", "pnl": r.get("pnl"),
                    "state": r.get("state")})
    order = {"open": 0, "waiting to buy": 1, "finished": 2,
             "could not buy": 3, "skipped for safety": 4}
    out.sort(key=lambda r: (order.get(r["category"], 9), -(r["ts"] or 0)))
    return out[:limit]


# -- shadow tests and proof, plain first ------------------------------
# Read-only. Shadow trades are pretend trades on saved prices: they
# are not real money and not the fake-money account, and nothing
# here can start a trade, set a proof bar, or lift the entries hold.
# Tables may be empty or not built yet (including other lanes' hive
# and learning tables, which this never reads); that is said plainly
# instead of raising. Queries are aggregates keyed by strategy plus
# one newest row each, never a walk through every saved row.

_SHADOW_KNOWN = {
    "kalshi-btc-15m-settle-vol1h-t12-edge3c-v1": (
        "Bitcoin 15-minute — about 12 minutes left",
        "Looks at the Bitcoin 15-minute question with about 12 "
        "minutes left. It only makes a pretend trade when the price "
        "looks at least 3 cents better than fair after fees.",
        "This needs roughly 1,100 pretend trades before it can "
        "prove much."),
    "kalshi-btc-15m-settle-vol1h-t10-edge3c-v1": (
        "Bitcoin 15-minute — about 10 minutes left",
        "The same Bitcoin 15-minute test, checked later, with "
        "about 10 minutes left. It only makes a pretend trade when "
        "the price looks at least 3 cents better than fair after "
        "fees.",
        "This needs roughly 1,100 pretend trades before it can "
        "prove much."),
    "coins-daily-vol-breakout-liquid10-binanceus-usdt-v1": (
        "Coins — strong daily jump",
        "Watches 10 big coins once a day. It makes a pretend buy "
        "after a strong jump up, then gets out when the rise fades "
        "or after 30 days.",
        "Daily tests are slow: this needs many months of results, "
        "and the past test expected only dimes a day."),
    "coins-daily-sma100-core3-binanceus-usdt-v1": (
        "Coins — 100-day average",
        "Watches Bitcoin, Ethereum and Solana once a day. It holds "
        "a pretend position while the price stays above its "
        "100-day average, and steps aside when it falls below.",
        "Daily tests are slow: this needs many months of results, "
        "and the past test expected only dimes a day."),
}


def _shadow_result(pnl, finished):
    if not finished:
        return "$0.00 in shadow (none finished yet)"
    if pnl > 0:
        return "made %s in shadow" % money(pnl)
    if pnl < 0:
        return "lost %s in shadow" % money(abs(pnl))
    return "$0.00 in shadow"


def _shadow_bar(farm, lane):
    def number(key):
        try:
            return float(_setting(farm, key, "") or "")
        except (TypeError, ValueError):
            return None
    trades = number("proof_min_oos_trades_%s" % lane)
    per_day = number("proof_min_dollars_per_day_%s" % lane)
    if not trades or trades <= 4 or not per_day or per_day <= 0:
        return ("No proof bar is set yet, so this is not proven: "
                "it paper-trades at reduced size when its real "
                "gates pass, and proof would only size it up.")
    return ("Proof bar set: at least %g trades on data it was not "
            "built on, and at least %s a day after fees."
            % (trades, money(per_day)))


def _shadow_last(decision, pick, checked, now):
    if decision and (not pick or (decision.get("ts") or 0)
                     >= (pick.get("decision_ts") or 0)):
        when = "%s (%s ago)" % (format_time(decision["ts"], True),
                                age_text(now - decision["ts"]))
        why = {
            "no_edge": ("it looked and made no pretend trade, "
                        "because the price was not good enough "
                        "after fees"),
            "no_model": ("it could not judge the window, because "
                         "there were not enough saved prices"),
            "shadow_pick": ("it made a pretend trade, because the "
                            "price looked at least 3 cents better "
                            "than fair after fees"),
        }.get(decision.get("verdict"),
              "it saved a check with no pretend trade")
        return "Last decision %s: %s." % (when, why)
    if pick:
        ts = pick.get("decision_ts") or pick.get("signal_ts")
        state = pick.get("state") or ""
        what = ("finished, " + _shadow_result(
                    float(pick.get("pnl") or 0), 1)
                if state == "closed" else
                "could not buy at a saved price" if state == "no_fill"
                else "still open" if state == "open"
                else "waiting for the next saved price")
        return ("Last pretend trade%s: %s, %s. The daily rule as "
                "tested is what triggered it; evidence-sized fake "
                "money goes in only if Risk and the caps allow."
                % (" " + format_time(ts, True) if ts else "",
                   pick.get("symbol") or "a coin", what))
    if checked:
        return ("Last check %s (%s ago) made no pretend trade."
                % (format_time(checked, True), age_text(now - checked)))
    return "No check is saved yet."


def shadow_plain(farm, now=None):
    """Held or not, data running, and every shadow test in plain
    words. Details (exact ids, fees, past-test numbers) ride along
    separately so the screen can keep them behind one click."""
    now = time.time() if now is None else now
    held = _setting(farm, "entries_hold") == "1"
    tables = {r["name"] for r in _rows(
        farm, "SELECT name FROM sqlite_master WHERE type='table'")}
    registry = _rows(
        farm, "SELECT * FROM strategy_registry "
              "ORDER BY lane, variant_id LIMIT 50") \
        if "strategy_registry" in tables else []
    picks, decisions, checked = {}, {}, {}
    if "shadow_picks" in tables:
        picks = {r["variant_id"]: r for r in _rows(farm, """
            SELECT variant_id, COUNT(*) rows,
             SUM(state='closed') finished,
             SUM(state='no_fill') no_fill,
             SUM(state IN ('open','pending_fill')) open_rows,
             SUM(state='closed' AND pnl>0) wins,
             SUM(state='closed' AND pnl<0) losses,
             COALESCE(SUM(CASE WHEN state='closed' THEN pnl END),0) pnl
            FROM shadow_picks GROUP BY variant_id""")}
    if "shadow_decisions" in tables:
        decisions = {r["variant_id"]: r for r in _rows(farm, """
            SELECT variant_id, COUNT(*) n, MAX(ts) ts
            FROM shadow_decisions GROUP BY variant_id""")}
    if "shadow_lane_state" in tables:
        checked = {r["variant_id"]: r["ts"] for r in _rows(farm, """
            SELECT variant_id, MAX(last_checked) ts
            FROM shadow_lane_state GROUP BY variant_id""")}
    strategies, last_check = [], None
    for row in registry:
        vid, lane = row["variant_id"], row.get("lane") or ""
        name, what, sample = _SHADOW_KNOWN.get(vid, (
            "%s test%s" % ((lane or "Shadow").title(),
                           " — " + row["timeframe"]
                           if row.get("timeframe") else ""),
            "A registered pretend-trade test. Its exact rule is in "
            "Show details.",
            "How many trades it needs is in Show details."))
        agg = picks.get(vid) or {}
        trades = int(agg.get("rows") or 0) - int(agg.get("no_fill") or 0)
        finished = int(agg.get("finished") or 0)
        pnl = float(agg.get("pnl") or 0)
        decision = (_rows(farm, "SELECT * FROM shadow_decisions "
                                "WHERE variant_id=? ORDER BY ts DESC "
                                "LIMIT 1", (vid,)) or [None])[0] \
            if "shadow_decisions" in tables else None
        pick = (_rows(farm, "SELECT * FROM shadow_picks WHERE "
                            "variant_id=? ORDER BY decision_ts DESC, "
                            "id DESC LIMIT 1", (vid,)) or [None])[0] \
            if "shadow_picks" in tables else None
        proof = (_rows(farm, "SELECT * FROM strategy_proof_records "
                             "WHERE variant_id=? ORDER BY recorded_ts "
                             "DESC, id DESC LIMIT 1", (vid,)) or [None])[0] \
            if "strategy_proof_records" in tables else None
        qualified, verdict = False, "No proof record is saved."
        if "strategy_proof_records" in tables:
            try:
                from .control import proof_verdict
                qualified, verdict = proof_verdict(farm, vid)[:2]
            except Exception:
                pass
        fresh = max([t for t in ((decisions.get(vid) or {}).get("ts"),
                                 checked.get(vid)) if t], default=None)
        if fresh and (last_check is None or fresh > last_check):
            last_check = fresh
        counts = ("%s so far (%s finished, %s still open or waiting"
                  "%s). %s, %s. %s."
                  % (plural(trades, "pretend trade"), finished,
                     int(agg.get("open_rows") or 0),
                     ", %s could not buy" % agg["no_fill"]
                     if agg.get("no_fill") else "",
                     plural(int(agg.get("wins") or 0), "win"),
                     plural(int(agg.get("losses") or 0), "loss",
                            "losses"),
                     _shadow_result(pnl, finished).capitalize()))
        if (decisions.get(vid) or {}).get("n"):
            counts += (" %s checked in all."
                       % plural(decisions[vid]["n"], "window"))
        details = ["Exact strategy: %s" % vid,
                   "Lane %s · %s · %s · saved status %s"
                   % (lane, row.get("timeframe") or "?",
                      row.get("universe") or "?",
                      row.get("status") or "?"),
                   "Fees: %s" % (row.get("fee_schedule_version") or "?"),
                   "Data the past test used: %s"
                   % (row.get("data_snapshot_id") or "?"),
                   "Strict proof says: %s Paper evidence sizing "
                   "is in the trade record." % verdict]
        if proof:
            details.append(
                "Newest past test (data it was not built on): %s "
                "trades, %s a trade after fees, %s a day. %s"
                % (proof.get("oos_trades"),
                   money(proof.get("expectancy_after_costs") or 0),
                   money(proof.get("expected_dollars_per_day") or 0),
                   proof.get("notes") or ""))
        if row.get("parameters"):
            details.append("Exact settings: %s" % row["parameters"])
        strategies.append({
            "variant_id": vid, "lane": lane, "name": name,
            "what": what, "trades": trades, "finished": finished,
            "wins": int(agg.get("wins") or 0),
            "losses": int(agg.get("losses") or 0), "pnl": pnl,
            "decisions": int((decisions.get(vid) or {}).get("n") or 0),
            "counts": counts, "sample": sample,
            "bar": _shadow_bar(farm, lane),
            "proof": "Proven." if qualified else "Not proven yet.",
            "qualified": bool(qualified),
            "last": _shadow_last(decision, pick, checked.get(vid), now),
            "freshness": ("Data last checked %s (%s ago)."
                          % (format_time(fresh, True),
                             age_text(now - fresh)) if fresh else
                          "No data check is saved yet."),
            "details": "\n".join(details)})
    trades = sum(s["trades"] for s in strategies)
    finished = sum(s["finished"] for s in strategies)
    pnl = sum(s["pnl"] for s in strategies)
    proven = sum(1 for s in strategies if s["qualified"])
    if not strategies:
        summary = ("No shadow tests are set up yet. Nothing is "
                   "proven, and no fake money is in a test.")
    else:
        summary = ("%s being tested: %s "
                   "so far, %s finished, %s. That signal record is "
                   "at tested size; the paper trades it triggers "
                   "use your fake-money account at evidence size, "
                   "never real money. %s"
                   % (plural(len(strategies), "strategy", "strategies"),
                      plural(trades, "pretend trade"), finished,
                      _shadow_result(pnl, finished),
                      "%s proven; the rest are not proven yet."
                      % proven if proven else "Not proven yet."))
    recording = (_setting(farm, "trading_recording") == "1"
                 or _setting(farm, "spot_continuous") == "1")
    running = ("Prices are still being saved and the shadow tests "
               "check them." if recording else
               "Price saving is off, so the shadow tests have "
               "nothing new to check.")
    running += (" Last shadow check %s (%s ago)."
                % (format_time(last_check, True),
                   age_text(now - last_check)) if last_check else
                " No shadow check is saved yet.")
    try:
        allowance = farm.trading.picks.summary(now)["allowance"]
    except Exception:
        allowance = None
    held_line = ("New trades are HELD by the entries hold. No new "
                 "fake money goes in; trades already open stay "
                 "watched and nothing was sold." if held else
                 "No fake money is set up yet, so no paper trade can "
                 "start." if allowance is None else
                 "New paper trades are ON: unproven trades smaller, "
                 "proven trades full size, and every real gate "
                 "still has to pass.")
    return {"held": held, "held_line": held_line,
            "running_line": running, "summary": summary,
            "strategies": strategies, "trades": trades,
            "finished": finished, "pnl": pnl, "proven": proven,
            "last_check": last_check,
            "held_reason": _setting(farm, "entries_hold_reason", "")}


def plain_summary(farm, now=None):
    """Running, fake money, trades, right now, and whether you
    needs to do anything. All from the real saved record."""
    now = time.time() if now is None else now
    t = farm.trading
    p = t.picks
    dyn = p.summary(now)
    recording = farm.get_setting("trading_recording") == "1"
    pause = t.rate_limit_state(now)
    snap = t.latest_snapshot()
    age = None if not snap else max(0, int(now - snap["ts"]))
    step = t.next_step()
    action_key = None

    if dyn["allowance"] is not None:
        rows = farm.q("SELECT state, filled, reason, pnl, external_id FROM dynamic_picks "
                      "ORDER BY id DESC")
        started = dyn["allowance"]
        pnl = dyn["pnl"]
        cash = dyn["cash"]
        current = started + pnl
        taken = sum(1 for r in my_trades(farm, now, limit=1000)
                    if r["source"] == "pick"
                    and r["category"] in ("open", "finished"))
        skipped = sum(1 for r in rows
                      if r["state"] in ("refused", "no_fill"))
        finished = dyn["settled"]
        waiting = sum(1 for r in rows if r["state"] == "pending")
        open_trades = sum(1 for r in rows if r["state"] == "open")
        last_skipped = next(
            (r for r in rows if r["state"] in ("refused", "no_fill")), None)
        set_aside, working = dyn["vault"], dyn.get("cap_working", dyn["working"])
        test_on = p.enabled()
        finished_pnl = sum(float(r.get("pnl") or 0) for r in rows
                           if r["state"] == "settled")
        skipped_safety = sum(1 for r in rows if r["state"] == "refused")
        could_not_buy = sum(1 for r in rows if r["state"] == "no_fill")
    else:
        b = t.balance()
        trades = t.paper_trades()
        started, pnl, cash = b["starting"], b["pnl"], b["available"]
        current = None if started is None else started + pnl
        taken = len(trades)
        refusals = farm.q(
            "SELECT * FROM trading_audit WHERE kind='risk_refusal' "
            "ORDER BY id DESC")
        skipped = len(refusals)
        finished = sum(1 for r in trades if r["state"] != "open")
        waiting = len(t.paper_orders(state="pending"))
        open_trades = sum(1 for r in trades if r["state"] == "open")
        last_skipped = ({"reason": refusals[0]["reason"], "state": "refused"}
                        if refusals else None)
        set_aside, working = b["vault"], b["committed"]
        test_on = farm.get_setting("trading_auto") == "1"
        finished_pnl, skipped_safety, could_not_buy = pnl, skipped, 0

    health = lane_health(farm, now)
    by_lane = {r["key"]: r for r in health}
    books = books_table(farm, now)
    main_book = next((r for r in books if r["key"] == "main"), {})
    waiting_approvals = _count(
        farm, "SELECT COUNT(*) c FROM approvals WHERE status='waiting'")
    if by_lane["coins"]["state"] == "off" and by_lane["kalshi"]["state"] == "off" \
            and started is None:
        running = "Nothing is running yet"
        doing = ("Nothing is picked for you. Click one fake-money "
                 "amount at the top of Start Here and the limits, "
                 "price saving and the test start by themselves. "
                 "Restoring a backup and file work are there too.")
        need = "Yes. One click: pick a fake-money amount above."
        action_key = None
    else:
        running = "Coins %s · Kalshi %s" % (by_lane["coins"]["state"],
                                             by_lane["kalshi"]["state"])
        doing_bits = []
        if pause["paused"] and recording:
            doing_bits.append(
                "Kalshi asked it to slow down and will start again by "
                "itself at %s. That pause does not stop coins."
                % format_time(pause["resume_ts"], with_zone=True))
        if waiting:
            doing_bits.append(plural(waiting, "fake order")
                              + " waiting for the next price check.")
        if open_trades:
            coin_waiting = sum(1 for r in my_trades(farm, now)
                               if r["category"] == "waiting to buy")
            doing_bits.append(
                "%s open or reserved%s."
                % (plural(open_trades, "fake trade"),
                   "; %d have bought nothing yet and are waiting to buy"
                   % coin_waiting if coin_waiting else ""))
        if last_skipped and not open_trades:
            reason = plain_reason(last_skipped["reason"], last_skipped["state"])
            doing_bits.append("It skipped the last pick because "
                              + reason[:1].lower() + reason[1:])
        if not doing_bits:
            doing_bits.append("Watching saved prices and waiting for a "
                              "pick worth testing." if recording or
                              by_lane["coins"]["state"] != "off" else
                              "Trading is off. File work is ready in Main Chat.")
        doing = " ".join(doing_bits)
        if waiting_approvals:
            need = ("Yes. %s waiting in Approvals."
                    % plural(waiting_approvals, "decision"))
            action_key = "approvals"
        elif recording and not test_on and dyn["allowance"] is not None:
            need = "Only if you want the fake-money test on."
            action_key = "picks"
        elif not recording and by_lane["coins"]["state"] == "off":
            need = "Only if you want trading or file work started."
            action_key = step["key"]
        else:
            need = "No. You do not need to do anything."

    shadow = shadow_plain(farm, now)
    if shadow["held"]:
        doing = doing.replace(
            "Watching saved prices and waiting for a pick worth testing.",
            "Saving prices and running pretend shadow tests only; "
            "no new trade will start.")
    if shadow["held"] and action_key == "picks":
        # Held means held: the first screen never invites you
        # to switch an unproven test on. Approvals and urgent
        # exits below still outrank this.
        need = "No. You do not need to do anything."
        action_key = None
    stop = stop_state_plain(farm)
    if stop["stopped"]:
        # An emergency stop blocks only what is new. Trades already
        # open stay watched and protected; they are never dumped
        # just because the stop was pressed.
        running = "Emergency Stop is on"
        doing = ("No new trades or work will start. Open coins stay "
                 "watched. Kalshi can only be checked when its feed is "
                 "available" + ("; it is paused until %s."
                 % format_time(pause["resume_ts"], with_zone=True)
                 if pause["paused"] else "."))
        need = "Only if you want new things running again — press Resume."
        action_key = None

    # An Ask-me-first exit outranks everything else on this screen,
    # the stop included: the stop banner above still says the stop
    # is on, and this trade is the one thing only you can finish.
    # Reading it changes nothing -- alerts.sync_exit_alerts, called
    # after a poll and when the window refreshes, owns the alert row
    # and the one desktop notification.
    urgent = urgent_exit_state(farm)
    action_button = ("Open Approvals" if action_key == "approvals"
                     else step["button"] if action_key else None)
    if urgent["urgent"]:
        running = "Needs you now"
        doing = urgent["text"]
        need = ("Yes. Press Decide now, read the trade, and kill it "
                "yourself or leave it paused.")
        action_key, action_button = "exit_approval", "Decide now"

    if started is None:
        money_line = "No fake money is set up yet."
    else:
        money_line = ("Fake money: Started with %s. Now %s before open price moves. "
                      "Actually bought %s. Reserved waiting %s. Free cash %s. Set aside %s.%s"
                      % (money(started), money(current),
                         money(main_book.get("bought", 0)),
                         money(main_book.get("reserved", working)),
                         money(cash), money(set_aside),
                         " Worth now %s (depth-walked sell value, exit fees out)."
                         % money(main_book["worth_now"])
                         if main_book.get("worth_now") is not None else ""))
    return {
        "running": running,
        "started": money(started),
        "current": money(current),
        "cash": money(cash),
        "money_line": money_line,
        "result": _result(finished_pnl, finished),
        "result_note": ("No finished trades yet" if not finished else
                        "%d finished trade%s, fees counted"
                        % (finished, "" if finished == 1 else "s")),
        "taken": str(taken),
        "skipped": str(skipped),
        "doing": doing,
        "watching": "\n".join(r["line"] for r in health[:3]),
        "health": health, "books": books,
        "worth_now": main_book.get("worth_now"),
        "unrealized": main_book.get("unrealized"),
        "skipped_safety": skipped_safety,
        "could_not_buy": could_not_buy,
        "approvals_waiting": waiting_approvals,
        "bought": main_book.get("bought"), "reserved": main_book.get("reserved"),
        "idle_reason": main_book.get("idle_reason", ""),
        "timezone": timezone_name(now),
        "need": need,
        "action_key": action_key,
        "action_button": action_button,
        "set_aside": money(set_aside),
        "working": money(working),
        "age": age,
        "pnl": pnl,
        "finished": finished,
        "stopped": stop["stopped"],
        "stop_banner": stop["banner"],
        "urgent": urgent["urgent"],
        "urgent_count": urgent["count"],
        "urgent_banner": urgent["banner"],
        "urgent_approval_id": urgent["approval_id"],
        "urgent_waiting": urgent["waiting"],
        "shadow": shadow, "entries_held": shadow["held"],
        "held_line": shadow["held_line"],
        "shadow_line": shadow["running_line"] + " " + shadow["summary"],
    }


# -- emergency stop, money lanes, who is working -----------------------
# Still presentation only: everything below reads the saved record
# (and, when another lane has built them, the farm's own read-only
# helpers). Pressing buttons and saving choices live in app.py.

LANE_LABELS = {
    "kalshi-15m": "15-minute and faster (fake)",
    "kalshi-longer": "Longer markets (fake)",
    "coins": "Coins (fake)",
    "gaps": "Price gaps (fake)",
    "polymarket": "Polymarket (fake)",
    "templates": "Templates",
    "income": "Real income",
}


def _truthy(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on",
                                          "stopped", "stop")
    return bool(value)


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _setting(farm, key, default=""):
    try:
        return farm.get_setting(key, default)
    except Exception:
        return default


def stop_state_plain(farm):
    """Is the emergency stop on? Farm.stop_state() when that lane
    has built it (a dict, a bool, or a word all work), otherwise
    the farm_stopped setting. Never guesses 'on'."""
    stopped, detail = None, ""
    fn = getattr(farm, "stop_state", None)
    if callable(fn):
        try:
            state = fn()
        except Exception:
            state = None
        if isinstance(state, dict):
            for key in ("stopped", "farm_stopped", "is_stopped",
                        "active", "on"):
                if key in state:
                    stopped = _truthy(state[key])
                    break
            detail = str(state.get("detail") or state.get("reason")
                         or state.get("text") or "")
            if state.get("banner") or state.get("banner_lanes"):
                lanes = state.get("banner_lanes") or {}
                banner = str(state.get("banner")
                             or state.get("text") or "")
                if not stopped and _setting(farm, "entries_hold") == "1":
                    banner = ("Emergency Stop is off, but new trades "
                              "are HELD: prices and shadow tests keep "
                              "running, no new fake money goes in.")
                return {"stopped": bool(stopped), "banner": banner,
                        "detail": detail, "banner_lanes": lanes}
        elif state is not None:
            stopped = _truthy(state)
    if stopped is None:
        stopped = _truthy(_setting(farm, "farm_stopped"))
    if stopped:
        banner = ("EMERGENCY STOP IS ON — no new trades or work will "
                  "start. Open coins stay watched; Kalshi can only be "
                  "checked when its feed is available. Nothing was dumped.")
    else:
        banner = ("Emergency Stop is off. Pressing it stops only new "
                  "trades and work. Open coins stay watched; Kalshi "
                  "needs its feed available.")
    return {"stopped": bool(stopped), "banner": banner,
            "detail": detail}


def _numbers(row):
    try:
        out = json.loads((row or {}).get("numbers") or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


_UNITS = {"s": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600,
          "d": 86400, "w": 604800}


def _length_seconds(row):
    n = _numbers(row)
    for key in ("timeframe_seconds", "duration_seconds", "seconds"):
        try:
            if n.get(key):
                return float(n[key])
        except (TypeError, ValueError):
            pass
    for text in (n.get("timeframe"), n.get("market_state"),
                 (row or {}).get("symbol"), (row or {}).get("ticker")):
        m = re.search(r"(\d+(?:\.\d+)?)\s*[- ]?(min|s|m|hr|h|d|w)\b",
                      str(text or "").lower())
        if not m:  # tickers run it together, like KXBTC15M
            m = re.search(r"(\d+)(m|h|d)$", str(text or "").lower())
        if m:
            return float(m.group(1)) * _UNITS[m.group(2)]
        if "15-minute" in str(text or "").lower():
            return 900.0
    return None


def _trade_lane(row):
    lane = str((row or {}).get("lane") or "").lower()
    if lane in ("coins", "shadow-coins") or "spot" in lane:
        return "coins"
    if lane == "polymarket":
        return "polymarket"
    if "arb" in lane or "gap" in lane:
        return "gaps"
    seconds = _length_seconds(row)
    # Picks saved before lengths were written down were all the one
    # 15-minute market, so an unknown length belongs there, not in
    # a made-up bucket.
    return "kalshi-longer" if seconds and seconds > 960 else "kalshi-15m"


def existing_trades(farm):
    """Trades you already has: open filled picks, the older
    paper book's open trades, and live coin campaigns no pick
    already speaks for. Waiting, unfilled orders are new entries,
    not existing trades, so they are not listed here."""
    out, mirrored = [], set()
    campaigns = {r["id"]: r for r in _rows(farm, "SELECT * FROM spot_campaigns")}
    _by_pick, _by_campaign, _by_arb = _position_maps(_unified(farm))
    for r in _rows(farm, "SELECT * FROM dynamic_picks "
                         "WHERE state IN ('open','pending') ORDER BY id"):
        if r.get("lane") == "coins" and r.get("external_id") is not None:
            mirrored.add(r["external_id"])
        if r.get("state") != "open" and not (
                r.get("filled") or r.get("external_id") is not None):
            continue
        lane = _trade_lane(r)
        # The stable keys the exit hooks actually use.
        key = ("coins-campaign:%s" % r["external_id"]
               if lane == "coins" and r.get("external_id") is not None
               else "%s-pick:%s" % ("coins" if lane == "coins"
                                    else "kalshi", r["id"]))
        campaign = campaigns.get(r.get("external_id")) if r.get("lane") == "coins" else None
        if campaign:
            plain = campaign_plain(campaign, position=_by_campaign.get(campaign["id"]))
            detail, waiting_buy = plain["detail"], plain["state"] == "waiting to buy"
        elif not r.get("filled"):
            detail = ("Waiting to buy · %s reserved · nothing bought yet"
                      % money(r.get("dollars") or 0))
            waiting_buy = True
        else:
            detail = ("%s · %s fake money used · open"
                      % (str(r.get("side") or "").title() or "Bought",
                         money(r.get("dollars") or 0)))
            waiting_buy = False
        out.append({"key": key, "source": "pick",
                    "id": r["id"], "lane": lane,
                    "lane_label": LANE_LABELS[lane],
                    "label": plain_symbol(r.get("symbol") or "Trade %s" % r["id"]),
                    "raw_label": str(r.get("symbol") or ""),
                    "detail": detail, "waiting_to_buy": waiting_buy,
                    "dollars": float(r.get("dollars") or 0)})
    for r in _rows(farm, "SELECT * FROM kalshi_paper "
                         "WHERE state='open' ORDER BY id"):
        dollars = float(r.get("contracts") or 0) * float(
            r.get("entry_price") or 0)
        out.append({"key": "kalshi-paper:%s" % r["id"],
                    "source": "paper",
                    "id": r["id"], "lane": "kalshi-15m",
                    "lane_label": LANE_LABELS["kalshi-15m"],
                    "label": plain_symbol(r.get("ticker") or "Trade %s" % r["id"]),
                    "raw_label": str(r.get("ticker") or ""), "waiting_to_buy": False,
                    "detail": "%s · %s fake · older test, open"
                              % (str(r.get("side") or "").title(),
                                 money(dollars)),
                    "dollars": dollars})
    for r in _rows(farm, "SELECT * FROM spot_campaigns "
                         "WHERE state!='CLOSED' ORDER BY id"):
        if r["id"] in mirrored:
            continue
        out.append({"key": "coins-campaign:%s" % r["id"],
                    "source": "campaign",
                    "id": r["id"], "lane": "coins",
                    "lane_label": LANE_LABELS["coins"],
                    "label": plain_symbol(r.get("product") or "Coin %s" % r["id"]),
                    "raw_label": str(r.get("product") or ""),
                    "detail": campaign_plain(r, position=_by_campaign.get(r["id"]))["detail"],
                    "waiting_to_buy": campaign_plain(r, position=_by_campaign.get(r["id"]))["state"] == "waiting to buy",
                    "dollars": float(r.get("start_money") or 0)})
    for t in out:
        t["backend_lane"] = ("coins" if t["lane"] == "coins"
                             else "kalshi")
    return out


def kill_choices(farm):
    """your saved auto-kill choices, nothing invented.

    Shape: {"trades": {"kalshi-pick:12": "auto"|"ask"},
            "lanes":  {"kalshi-15m": "auto", "coins": "ask"}}
    The trading lane's exit-permission table is the real record
    (trade scope, plus type scope for market lengths and lane
    scope for coins); the emergency_kill_choices setting is only
    the fallback when that table is not there. Missing means not
    chosen, which is always ask-me-first."""
    fn = getattr(getattr(farm, "trading", None), "exit_permissions",
                 None)
    if callable(fn):
        try:
            out = {"trades": {}, "lanes": {}}
            for r in fn() or []:
                if r.get("permission") not in ("auto", "ask"):
                    continue
                scope = "trades" if r.get("scope") == "trade" else "lanes"
                out[scope][str(r.get("key"))] = r["permission"]
            return out
        except Exception:
            pass
    try:
        raw = json.loads(_setting(farm, "emergency_kill_choices")
                         or "{}")
    except Exception:
        raw = {}
    out = {"trades": {}, "lanes": {}}
    if isinstance(raw, dict):
        for scope in out:
            part = raw.get(scope)
            if isinstance(part, dict):
                out[scope] = {str(k): v for k, v in part.items()
                              if v in ("auto", "ask")}
    return out


def effective_kill_policy(trade, choices):
    """(policy, where it came from). A trade choice beats its lane;
    not chosen anywhere is ask me first — only you kills it."""
    choices = choices or {"trades": {}, "lanes": {}}
    if trade.get("key") in (choices.get("trades") or {}):
        return choices["trades"][trade["key"]], "trade"
    for key in (trade.get("lane"), trade.get("backend_lane")):
        if key in (choices.get("lanes") or {}):
            return choices["lanes"][key], "lane"
    return "ask", "not chosen"


def _age(seconds):
    return age_text(seconds)


def _freshness(ts, now, never="Never checked", stale=False):
    if not ts:
        return never
    return (("Not fresh — last good check %s (%s ago)" if stale
             else "Checked %s (%s ago)")
            % (format_time(ts), age_text(now - ts)))

def _text_ts(value):
    return parse_saved_time(value)


def money_lanes(farm, now=None):
    """One reconciled row per lane: the math lives in
    core.Farm.money_board_data (work lane) so every screen reads the
    same numbers; UI-only truth (lane state, waiting-to-buy) is
    layered on without recomputing money."""
    now = time.time() if now is None else now
    lanes = farm.money_board_data(now)["lanes"]
    by = {r["key"]: r for r in lanes}
    health = {r["key"]: r for r in lane_health(farm, now)}
    for key, hk in (("kalshi-15m","kalshi"),("kalshi-longer","kalshi"),("coins","coins"),("gaps","gaps")):
        if key in by and hk in health: by[key]["state"] = health[hk]["state"]
    for r in lanes: r.setdefault("waiting_to_buy",0); r.setdefault("open_value",None); r.setdefault("state","")
    for trade in my_trades(farm, now):
        lane = by.get(trade["lane"])
        if lane and trade["category"] == "waiting to buy": lane["waiting_to_buy"] += 1
    return lanes

def _person(raw, kind):
    if isinstance(raw, str):
        return {"name": raw, "kind": kind, "doing": "", "state": ""}
    if not isinstance(raw, dict):
        return None
    name = (raw.get("name") or raw.get("role") or raw.get("title")
            or raw.get("agent") or kind.title())
    doing = (raw.get("doing") or raw.get("task") or raw.get("job")
             or raw.get("current_task") or raw.get("working_on")
             or raw.get("detail") or "")
    if isinstance(doing, dict):
        doing = (doing.get("title") or doing.get("name")
                 or doing.get("detail") or "")
    return {"name": str(name), "kind": kind, "doing": str(doing or ""),
            "state": str(raw.get("status") or raw.get("state") or ""),
            "lane": str(raw.get("lane") or raw.get("base") or ""),
            "crew": [str(c.get("name") or c.get("role"))
                     for c in (raw.get("core_crew") or [])
                     if isinstance(c, dict)]}


def _people(raw, kind):
    if isinstance(raw, dict):
        raw = raw.get("agents") or raw.get("workers") or [raw]
    return [p for p in (_person(r, kind) for r in (raw or [])) if p]


def swarm_plain(farm):
    """Who is working on what, one plain line plus the detail.

    Reads the farm's own swarm, in whatever reasonable shape it
    returns — coordinator/leads/workers, a flat agent list, or a
    ready-made line. The one swarm the farm built at startup, not
    a fresh one reseeded on every screen refresh. Missing or
    broken means said plainly, never invented."""
    try:
        swarm = getattr(farm, "swarm", None)
        if swarm is None:
            from .swarm import Swarm
            swarm = Swarm(farm)
        status = swarm.status()
        chart = swarm.org_chart() if hasattr(swarm, "org_chart") else {}
        if isinstance(status, dict):
            status = dict(status, org_chart=chart)
            if not status.get("leads"):
                status["leads"] = chart.get("leads") or []
    except Exception:
        return {"available": False, "coordinator": None, "leads": [],
                "workers": [], "details": "",
                "line": "Who is working: not available yet."}
    coordinator, leads, workers, ready = None, [], [], ""
    labels = True
    if isinstance(status, str):
        ready = status
    elif isinstance(status, (list, tuple)):
        workers = _people(list(status), "worker")
    elif isinstance(status, dict):
        ready = str(status.get("line") or status.get("summary")
                    or status.get("text") or "")
        labels = status.get("labels_visible", True) is not False
        if status.get("coordinator") is not None:
            coordinator = _person(status["coordinator"], "coordinator")
        raw_leads = status.get("leads") or status.get("bases") or []
        leads = _people(raw_leads, "lead")
        for raw in (raw_leads if isinstance(raw_leads, list) else []):
            if isinstance(raw, dict):
                workers += _people(raw.get("workers")
                                   or raw.get("drones") or [], "worker")
        workers += _people(status.get("workers") or status.get("drones")
                           or [], "worker")
        for p in _people(status.get("agents") or [], "worker"):
            kind = (p["state"] + " " + p["name"]).lower()
            if coordinator is None and "coordinator" in kind:
                coordinator = dict(p, kind="coordinator")
            elif "lead" in kind:
                leads.append(dict(p, kind="lead"))
            else:
                workers.append(p)
    everyone = ([coordinator] if coordinator else []) + leads + workers
    busy = [p for p in everyone if p["doing"]
            or p["state"].lower() in ("running", "working", "busy",
                                      "active")]
    if ready:  # the swarm's own line knows its crews best
        line = ready if ready.lower().startswith("who") \
            else "Who is working: " + ready
    elif not everyone:
        line = "Who is working: nobody right now."
    elif not busy:
        line = ("Who is working: nobody right now — %d lead%s and "
                "%d worker%s standing by."
                % (len(leads), "" if len(leads) == 1 else "s",
                   len(workers), "" if len(workers) == 1 else "s"))
    else:
        shown = "; ".join(
            "%s%s" % (p["name"], " — " + p["doing"] if p["doing"] else "")
            for p in busy[:3])
        line = "Who is working: " + shown + (
            " (+%d more)" % (len(busy) - 3) if len(busy) > 3 else "") + "."
    details = ("Worker labels are hidden. Untick Hide worker "
               "labels to see the coordinator, leads and crews."
               if not labels else "\n".join(
        "%s (%s)%s%s%s" % (p["name"], p["kind"],
                         ": " + p["doing"] if p["doing"] else "",
                         " [%s]" % p["state"] if p["state"] else "",
                         " · core crew: " + ", ".join(p.get("crew") or [])
                         if p.get("crew") else "")
        for p in everyone))
    return {"available": True, "coordinator": coordinator,
            "leads": leads, "workers": workers, "line": line,
            "details": details, "labels_visible": labels}


def _like(query):
    return "%" + str(query).replace("\\", "\\\\").replace(
        "%", "\\%").replace("_", "\\_") + "%"


def search_everything(farm, query, limit=120):
    """Grouped, clickable search over the saved record and files.

    New engine search helpers are used when integration provides
    them, but the window does not depend on them.
    """
    query = str(query or "").strip()
    if not query:
        return []
    like, out, seen = _like(query), [], set()

    def add(group, title, detail, target):
        key = (group, title, str(target))
        if key not in seen and len(out) < limit:
            seen.add(key)
            out.append({"group": group, "title": str(title),
                        "detail": str(detail or ""), "target": target})

    try:
        from .records import RecordsKeeper
        for r in RecordsKeeper(farm).search_records(query).get("items", []):
            add("Trades and records", r.get("label") or r.get("kind"),
                r.get("reason") or r.get("state") or r.get("path") or "",
                ("trading", "memory"))
    except Exception:
        pass
    for owner in (farm, getattr(farm, "trading", None)):
        for name in ("search_trades", "search_records"):
            fn = getattr(owner, name, None)
            if callable(fn):
                try:
                    for r in fn(query) or []:
                        if isinstance(r, dict):
                            add("Trades and records",
                                r.get("title") or r.get("label") or r.get("symbol"),
                                r.get("detail") or r.get("reason") or "",
                                ("trading", "picks"))
                except Exception:
                    pass
    for r in _rows(farm, "SELECT * FROM bases WHERE name LIKE ? ESCAPE '\\' "
                         "OR lane LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\'",
                   (like, like, like)):
        chat = _rows(farm, "SELECT id FROM chats WHERE base_id=? ORDER BY id",
                     (r["id"],))
        add("Bases", r["name"], r.get("description") or r.get("lane"),
            ("chat", chat[0]["id"]) if chat else ("tab", "Main Chat"))
    for r in _rows(farm, "SELECT a.*,b.name base_name FROM agents a "
                         "LEFT JOIN bases b ON b.id=a.base_id "
                         "WHERE a.name LIKE ? ESCAPE '\\' OR a.role LIKE ? ESCAPE '\\'",
                   (like, like)):
        chat = _rows(farm, "SELECT id FROM chats WHERE agent_id=? ORDER BY id",
                     (r["id"],))
        add("Drones", r["name"], "%s · %s" % (r.get("base_name") or "",
                                              r.get("role") or ""),
            ("chat", chat[0]["id"]) if chat else ("tab", "Main Chat"))
    trades = my_trades(farm, limit=1000)
    low = query.lower()
    for r in trades:
        if low in " ".join(str(r.get(k) or "") for k in
                           ("label", "raw", "category", "detail", "reason")).lower():
            add("Trades", "%s — %s" % (r["label"], r["category"]),
                "%s · %s" % (r["when"], r["detail"]),
                ("trading", "coins" if r["lane"] == "coins" else "picks"))
    for r in _rows(farm, "SELECT * FROM trade_record_index WHERE symbol LIKE ? "
                         "ESCAPE '\\' OR lane LIKE ? ESCAPE '\\' OR state LIKE ? "
                         "ESCAPE '\\' ORDER BY created DESC LIMIT 40",
                   (like, like, like)):
        add("Records", plain_symbol(r.get("symbol")) + " record",
            "%s · %s · %s entries" % (format_time(r.get("created"), True),
                                      r.get("state"), r.get("entry_count")),
            ("trading", "memory"))
    for r in _rows(farm, "SELECT * FROM trade_records WHERE summary LIKE ? "
                         "ESCAPE '\\' ORDER BY id DESC LIMIT 30", (like,)):
        add("Records", "Trade record %s" % r.get("pick_id"),
            str(r.get("summary") or "")[:240], ("trading", "memory"))
    for r in _rows(farm, "SELECT * FROM tasks WHERE title LIKE ? ESCAPE '\\' "
                         "OR instruction LIKE ? ESCAPE '\\' OR report LIKE ? "
                         "ESCAPE '\\' OR output_path LIKE ? ESCAPE '\\' "
                         "ORDER BY id DESC LIMIT 40", (like,) * 4):
        add("Jobs", r["title"], "%s · %s · %s" % (
            r.get("created") or "", r.get("status"),
            Path(r["output_path"]).name if r.get("output_path") else ""),
            ("tab", "Creep Board"))
    for r in _rows(farm, "SELECT * FROM money_items WHERE name LIKE ? ESCAPE '\\' "
                         "OR lane LIKE ? ESCAPE '\\' OR blocked_on LIKE ? "
                         "ESCAPE '\\' OR path LIKE ? ESCAPE '\\'", (like,) * 4):
        add("Money", r["name"], "%s · %s%s" % (
            r.get("lane"), r.get("status"),
            " · needs " + r["blocked_on"] if r.get("blocked_on") else ""),
            ("tab", "Money Board"))
    for r in _rows(farm, "SELECT * FROM approvals WHERE detail LIKE ? ESCAPE '\\' "
                         "OR kind LIKE ? ESCAPE '\\' OR result LIKE ? ESCAPE '\\' "
                         "ORDER BY id DESC LIMIT 30", (like,) * 3):
        add("Approvals", approval_plain(r)["title"],
            "%s · %s" % (r.get("created") or "", r.get("status")),
            ("tab", "Approvals"))
    for r in _rows(farm, "SELECT c.id,c.title,m.text,m.created FROM messages m "
                         "JOIN chats c ON c.id=m.chat_id WHERE m.text LIKE ? "
                         "ESCAPE '\\' ORDER BY m.id DESC LIMIT 30", (like,)):
        add("Chats", r["title"], "%s · %s" % (r.get("created"),
                                              str(r["text"])[:200]),
            ("chat", r["id"]))
    # File names only, bounded, no hidden folders and no content scan.
    roots = []
    data = getattr(farm, "data_dir", None)
    if data:
        roots.append(Path(data))
    for key in ("output", "source"):
        value = _setting(farm, key, "")
        if value:
            roots.append(Path(value).expanduser())
    checked = 0
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            checked += 1
            if checked > 4000 or len(out) >= limit:
                break
            if any(part.startswith(".") for part in path.parts):
                continue
            if path.is_file() and low in path.name.lower():
                add("Files", path.name, str(path.parent), ("file", str(path)))
    return out


def approval_plain(row):
    """A decision card in plain words; raw JSON stays in Details."""
    kind = str((row or {}).get("kind") or "")
    labels = {"trade_exit": "Fake trade needs your decision",
              "outward": "Something ready for you to send or list",
              "dreaming": "Memory note to read",
              "shell": "Command to run on this computer",
              "destructive": "Move a file to trash"}
    payload = str((row or {}).get("payload") or "")
    detail = str((row or {}).get("detail") or "")
    parsed = _json_value(payload, {})
    lines = []
    if kind == "trade_exit":
        lines.append(detail or "A fake trade is paused and waiting for you.")
        for key, label in (("symbol", "Trade"), ("product", "Trade"),
                           ("ticker", "Trade"), ("reason", "Why"),
                           ("current_price", "Last saved price"),
                           ("price", "Last saved price"),
                           ("pnl", "Made or lost so far"),
                           ("dollars", "Fake money used")):
            if isinstance(parsed, dict) and parsed.get(key) not in (None, ""):
                value = parsed[key]
                lines.append("%s: %s" % (label, plain_symbol(value)
                                         if label == "Trade" else value))
        lines.append("If you do nothing, it stays paused and no second "
                     "alert is made for the same exit.")
    elif kind == "dreaming":
        lines.append(detail)
        # The payload is normally a report path. Read the actual note
        # when it is a local text file, so approval is never blind.
        path = Path(payload).expanduser() if payload else None
        if path and path.is_file() and path.stat().st_size <= 200000:
            try:
                lines.append(path.read_text(errors="ignore", encoding="utf-8")[:8000])
            except Exception:
                lines.append("The note file could not be read: " + payload)
        elif (payload and not payload.startswith(("/", "~"))
                and not (len(payload) > 2 and payload[1] == ":"
                         and payload[2] in "\\/")):
            lines.append(payload)
        elif payload:
            lines.append("Note file: " + payload)
    elif kind == "shell":
        lines += [detail, "Exact command:", payload,
                  "Approving asks one final time before anything runs."]
    else:
        lines.append(detail)
        if payload and not payload.lstrip().startswith(("{", "[")):
            lines.append(payload)
    if row.get("result"):
        lines.append("Result: " + str(row["result"]))
    return {"title": labels.get(kind, kind.replace("_", " ").title()
                                or "Decision"),
            "text": "\n".join(x for x in lines if x),
            "raw": payload}


CHAT_EXAMPLES = ("Is crypto running?", "Show my trades",
                 "What happened today?", "Why did we lose?")


def _trade_lines(rows, limit=12):
    return ["• %s — %s · %s · %s" % (r["label"], r["category"],
                                     r["when"], r["detail"])
            for r in rows[:limit]]


def answer_chat(farm, request, context=None, now=None):
    """Direct read-only answers from the same record as the screens.

    Returns None for a genuinely unknown question. It never starts
    a trade, scan, job, model call or network request.
    """
    now = time.time() if now is None else now
    low = re.sub(r"\s+", " ", str(request or "").strip().lower())
    context = context or {}
    agent, base = context.get("agent") or {}, context.get("base") or {}
    health = lane_health(farm, now)
    summary = plain_summary(farm, now)
    trades = my_trades(farm, now)

    if agent and any(x in low for x in ("watching", "doing", "working on",
                                        "what are you", "what do you", "your job")):
        name = str(agent.get("name") or "This drone")
        tasks = _rows(farm, "SELECT * FROM tasks WHERE agent_id=? "
                            "ORDER BY id DESC LIMIT 5", (agent.get("id"),))
        if "coin" in (name + str(agent.get("role") or "")).lower():
            scans = _rows(farm, "SELECT * FROM spot_scans WHERE ts="
                                "(SELECT MAX(ts) FROM spot_scans) ORDER BY product")
            lines = [health[0]["line"]]
            if scans:
                lines.append("Last full check: " + ", ".join(
                    "%s $%.4g" % (plain_symbol(r["product"]), r["price"] or 0)
                    for r in scans) + ".")
            lines += _trade_lines([r for r in trades if r["lane"] == "coins"
                                   and r["category"] in ("open", "waiting to buy")])
            return "\n".join(lines)
        lines = ["%s%s." % (name, " in " + base["name"] if base.get("name") else ""),
                 str(agent.get("role") or "No role saved."),
                 health[0]["line"], health[1]["line"]]
        lines += ["• %s — %s · %s" % (r["title"], r["status"], r.get("created"))
                  for r in tasks] or ["No file job is saved for this drone yet."]
        return "\n".join(lines)
    if low in ("help", "help?", "what can you do", "what can you do?"):
        return ("Ask me: " + " · ".join(CHAT_EXAMPLES) +
                "\nOr pick a work folder and press a job button. "
                "Questions never trade or start jobs.")
    if any(x in low for x in ("buying so little", "bought so little",
                              "why so little", "strategy", "target",
                              "expected", "dollars a day", "time tied")):
        active = [r for r in trades if r["category"] in ("open", "waiting to buy")]
        lines = [summary["money_line"], summary.get("idle_reason", "")]
        lines += _trade_lines(active) or ["No active strategy is saved."]
        lines.append("Targets and expected dollars are estimates, not promises.")
        return "\n".join(x for x in lines if x)
    if any(x in low for x in ("show my trades", "my trades", "list trades",
                              "what trades", "open trades", "trades?")):
        active = [r for r in trades if r["category"] in ("open", "waiting to buy")]
        finished = [r for r in trades if r["category"] == "finished"]
        lines = ["%s. %s finished. %s skipped for safety. %s could not buy."
                 % (plural(len(active), "open or waiting fake trade"),
                    len(finished), summary["skipped_safety"],
                    summary["could_not_buy"])]
        lines += _trade_lines(active) or ["Nothing is open or waiting to buy."]
        if finished:
            lines.append("Newest finished:")
            lines += _trade_lines(finished, 8)
        return "\n".join(lines)
    if "today" in low or "what happened" in low:
        local = local_datetime(now)
        start = local_midnight(local.date()).timestamp()
        picks = _rows(farm, "SELECT * FROM dynamic_picks")
        judged = [r for r in picks if (r.get("created") or 0) >= start]
        finished = [r for r in picks if r.get("state") == "settled"
                    and (r.get("outcome_ts") or r.get("created") or 0) >= start]
        scans = _count(farm, "SELECT COUNT(*) c FROM spot_scans WHERE ts>=?", (start,))
        tasks = _rows(farm, "SELECT * FROM tasks WHERE substr(created,1,10)=?",
                      (local.date().isoformat(),))
        income = _rows(farm, "SELECT * FROM income WHERE day=?",
                       (local.date().isoformat(),))
        lines = ["Today (%s, %s):" % (local.date().isoformat(), timezone_name(now)),
                 health[0]["line"], health[1]["line"],
                 "%s judged today. %s finished today: %s. %s coin price rows saved."
                 % (plural(len(judged), "pick"), len(finished),
                    _result(sum(float(r.get("pnl") or 0) for r in finished),
                            len(finished)), scans),
                 "%s today. Real income recorded today: %s."
                 % (plural(len(tasks), "file job"),
                    money(sum(float(r.get("amount") or 0) for r in income))),
                 "Needs you: %s." % plural(summary["approvals_waiting"],
                                            "approval")]
        lines += _trade_lines([r for r in trades if (r["ts"] or 0) >= start], 8)
        return "\n".join(lines)
    if any(x in low for x in ("why are we losing", "why am i losing", "why did we lose",
                              "why losing", "why did it lose", "losses")):
        settled = [r for r in _rows(farm, "SELECT * FROM dynamic_picks")
                   if r.get("state") == "settled"]
        losses = sorted([r for r in settled if float(r.get("pnl") or 0) < 0],
                        key=lambda r: float(r.get("pnl") or 0))
        total = sum(float(r.get("pnl") or 0) for r in settled)
        if not settled:
            return "No fake trade has finished yet, so there is no finished loss to explain."
        if not losses:
            return ("The finished main test is not losing: %s from %s."
                    % (_result(total, len(settled)), plural(len(settled), "trade")))
        fees = sum(float(r.get("fee") or 0) + float(r.get("exit_fee") or 0)
                   for r in settled)
        lines = ["Finished main test: %s from %s. Fees in those finished "
                 "trades were %s." % (_result(total, len(settled)),
                                      plural(len(settled), "trade"), money(fees)),
                 "The losing finished trades were:"]
        for r in losses[:10]:
            lines.append("• %s · %s · lost %s · %s fake money used · entry note: %s"
                         % (plain_symbol(r.get("symbol")),
                            format_time(r.get("outcome_ts") or r.get("created"), True),
                            money(abs(float(r.get("pnl") or 0))),
                            money(r.get("dollars") or 0),
                            (plain_reason(r.get("reason")) if str(r.get("reason") or "").lower() not in ("", "done") else "no plain cause saved")))
        lines.append("That is what the record proves. It does not prove one "
                     "single cause, and skipped picks are not losses.")
        return "\n".join(lines)
    if ("coin" in low or "crypto" in low) and "kalshi" in low:
        lines = [health[0]["line"], health[1]["line"], ""]
        for book in summary["books"]:
            if book["key"] in ("main", "coins", "older", "gaps"):
                lines.append("• %s: started %s, now %s, free %s, "
                             "bought %s, reserved waiting %s, finished %s. %s"
                             % (book["label"], money(book.get("started")),
                                money(book.get("now")), money(book.get("free")),
                                money(book.get("bought")), money(book.get("reserved")),
                                _result(float(book.get("finished_result") or 0),
                                        book.get("finished") or 0), book["note"]))
        return "\n".join(lines)
    if any(x in low for x in ("crypto running", "coins running", "is crypto",
                              "everything paused", "what is running",
                              "running or", "status", "kalshi running",
                              "is it running", "lane")):
        return "\n".join([summary["running"]] + [r["line"] for r in health]
                         + ["Needs you: " + summary["need"]])
    if any(x in low for x in ("how much", "money", "balance", "income",
                              "worth", "free cash")):
        lines = [summary["money_line"]]
        for book in summary["books"]:
            lines.append("• %s: now %s · free %s · bought %s, reserved waiting %s · %s"
                         % (book["label"], money(book.get("now")),
                            money(book.get("free")), money(book.get("bought")), money(book.get("reserved")),
                            book["note"]))
        return "\n".join(lines)
    if "approval" in low or "needs me" in low or "need me" in low:
        rows = _rows(farm, "SELECT * FROM approvals WHERE status='waiting' "
                           "ORDER BY id")
        return ("\n".join(["%s waiting." % plural(len(rows), "decision")] +
                          ["• %s · %s" % (approval_plain(r)["title"],
                                           r.get("created")) for r in rows])
                if rows else "Nothing is waiting in Approvals.")
    if any(x in low for x in ("template", "pack", "sell")):
        items = _rows(farm, "SELECT * FROM money_items WHERE lower(lane)='templates'")
        return ("\n".join(["%s." % plural(len(items), "template pack")] +
                          ["• %s — %s%s · updated %s"
                           % (r["name"], r["status"],
                              " · needs " + r["blocked_on"] if r.get("blocked_on") else "",
                              r.get("updated")) for r in items])
                if items else "No template pack is saved yet.")
    if any(x in low for x in ("job", "task", "creep", "file work", "working")):
        tasks = _rows(farm, "SELECT * FROM tasks ORDER BY id DESC LIMIT 10")
        return "\n".join([health[2]["line"]] +
                         ["• %s — %s · %s" % (r["title"], r["status"],
                                               r.get("created")) for r in tasks])
    if any(x in low for x in ("price gap", "arbitrage", "gaps")):
        return (health[3]["line"] + ". Both fake legs are placed "
                "only when a real gap clears both fees, slippage "
                "and the safety margin; no real money moves.")
    if any(x in low for x in ("watcher", "background")):
        return "\n".join(r["line"] for r in health)
    if any(x in low for x in ("record", "memory", "keeper")):
        return ("%s trade records indexed. %s picks saved. Open Trading, "
                "Records for the files and any record problem."
                % (_count(farm, "SELECT COUNT(*) c FROM trade_record_index"),
                   _count(farm, "SELECT COUNT(*) c FROM dynamic_picks")))
    if any(x in low for x in ("base", "drone", "hive", "crew")):
        bases = _rows(farm, "SELECT * FROM bases ORDER BY id")
        return "\n".join(["%s." % plural(len(bases), "base")] +
                         ["• %s — %s" % (r["name"], r.get("description") or r.get("lane"))
                          for r in bases])
    # A named coin/market gets its own record, not a chat echo.
    for code, name in COIN_NAMES.items():
        if code.lower() in low.split() or name.lower() in low:
            rows = [r for r in trades if code in str(r.get("raw") or "").upper()]
            scans = _rows(farm, "SELECT * FROM spot_scans WHERE product LIKE ? "
                                "ORDER BY ts DESC LIMIT 1", (code + "%",))
            lines = [health[0]["line"]]
            if scans:
                lines.append("%s last saved price $%.4g at %s (%s ago)."
                             % (name, scans[0]["price"] or 0,
                                format_time(scans[0]["ts"]),
                                age_text(now - scans[0]["ts"])))
            lines += _trade_lines(rows, 8) or ["No saved trade for %s." % name]
            return "\n".join(lines)
    return None
