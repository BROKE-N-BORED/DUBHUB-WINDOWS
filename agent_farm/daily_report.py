"""One plain report for one local day. Reading only, paper only.

The day is the computer's own local day, the way the rest of the app
uses the one system-local clock in timeutil.py
-- no city or time zone is written into the code, so the report rolls
over at midnight where the PC actually is.

Honest edges, stated here and in the words you reads:

* Lanes never mix. 15-minute and faster, longer markets and coins
  are separate fake money; a price-gap check is not a trade and made
  nothing; templates earn nothing here; real income counts once,
  under Real income, on the day it was recorded. There is no single
  added-up "today" number, because that number would be a lie.
* Made or lost is trades that FINISHED that day, fees already inside
  the saved result. Taken is money that really went in that day;
  skipped is picks judged and refused that day. A trade taken
  yesterday and finished today counts in both places, on its own
  days, and the words say which is which.
* Learned comes from the graded record itself: Grader and
  Memory/Dreaming lines saved that day, and the learning reason
  saved inside that day's picks. Skipped picks are counted as would
  have won or lost, never as dollars, because no money was in them.
* Lane heartbeats keep only the latest check, so today's gaps can be
  read and an older day's cannot. An older report says so instead of
  rebuilding a day nobody saved.
"""
from .timeutil import clock_text, day_bounds, format_time as _local_time, local_date, local_datetime, parse_saved_time, zone_abbrev
import json
import re
import time
from pathlib import Path
from datetime import date, datetime, time as day_time, timedelta

from .alerts import _clean
from .plain import LANE_LABELS, _age, _rows, _trade_lane, money

TRADE_LANES = ("kalshi-15m", "kalshi-longer", "coins", "polymarket")
BEAT_LABELS = {"kalshi-5m": "5-minute", "kalshi-15m": "15-minute",
               "kalshi-longer": "Longer markets", "coins": "Coins",
               "watcher": "Background watcher",
               "kalshi-history": "History", "history": "History",
               "gaps": "Price gaps", "alerts": "Alerts"}


def _plain_error(text):
    text = _clean(text, 300)
    text = re.sub(r"\b\w*(?:Error|Exception):\s*", "", text)
    text = text.replace("429", "the feed asked it to slow down")
    return text.strip(" ;") or "A saved problem with no words on it."


def _day_of(day, now):
    if day is None:
        return local_datetime(now).date()
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, date):
        return day
    return date.fromisoformat(str(day)[:10])


def _numbers(row):
    try:
        out = json.loads((row or {}).get("numbers") or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _plural(n, word):
    if n == 1:
        return "1 " + word
    return "%d %s" % (n, word[:-1] + "ies" if word.endswith("y")
                      else word + "s")


def _result(net, finished, what="finished trade"):
    if not finished:
        return "no %ss" % what
    if net > 0:
        return "made %s (%s)" % (money(net), _plural(finished, what))
    if net < 0:
        return "lost %s (%s)" % (money(abs(net)), _plural(finished, what))
    return "broke even (%s)" % _plural(finished, what)


def _learning(farm, start, end, picks_today):
    roles = _rows(farm, "SELECT dynamic_roles.*, "
                        "dynamic_picks.state AS pick_state "
                        "FROM dynamic_roles LEFT JOIN dynamic_picks "
                        "ON dynamic_picks.id=dynamic_roles.pick_id "
                        "WHERE dynamic_roles.ts>=? AND dynamic_roles.ts<? "
                        "AND dynamic_roles.role IN ('Grader',"
                        "'Memory/Dreaming') ORDER BY dynamic_roles.id",
                  (start, end))
    graded, lessons = {}, []
    for r in roles:
        if r.get("role") == "Grader":
            graded[r.get("pick_id")] = r   # one pick, however many rows
        elif _clean(r.get("reason"), 400):
            lessons.append(_clean(r.get("reason"), 400))
    # The pick's own state decides, never the grader row's shape:
    # an open or refused pick with a grader note is not a finished
    # trade (the XP report once claimed 59 finished over 10 real).
    skipped = [r for r in graded.values()
               if r.get("pick_state") in ("refused", "no_fill")]
    taken = [r for r in graded.values()
             if r.get("pick_state") == "settled"]
    won = sum(1 for r in skipped
              if (_numbers(r).get("shadow_pnl") or 0) > 0)
    lost = sum(1 for r in skipped
               if (_numbers(r).get("shadow_pnl") or 0) < 0)
    # One labelled line per lane/timeframe: the LATEST pick's actual
    # bar/size/timing numbers, never contradicting reason strings.
    latest = {}
    for r in picks_today:
        n = _numbers(r)
        if any(n.get(k) is not None for k in
               ("learning_extra_edge", "learning_factor",
                "learning_timing_factor")) or _clean(
                n.get("learning_reason"), 400).startswith("Learned"):
            latest[(_trade_lane(r), str(n.get("timeframe") or ""))] = r
    changed = []
    lines = []
    if taken or skipped:
        lines.append("Checked %s and %s with no money in them."
                     % (_plural(len(taken), "finished trade"),
                        _plural(len(skipped), "skipped pick")))
    if skipped:
        flat = len(skipped) - won - lost
        lines.append("Of the skipped picks, %d would have won and "
                     "%d would have lost%s. No money was in them, so "
                     "they are not dollars made or lost."
                     % (won, lost,
                        ", and %d broke even" % flat if flat else ""))
    shown = list(dict.fromkeys(lessons))
    if shown:
        lines.append("%s saved with their trades; latest: %s"
                     % (_plural(len(shown), "lesson"), shown[-1]))
    for (lane, tf), r in sorted(latest.items()):
        n = _numbers(r)
        reason = _clean(n.get("learning_reason"), 300)
        size = float(n.get("learning_factor") or 1)
        timing = float(n.get("learning_timing_factor") or 1)
        if abs(size - 1) < 0.0005 and abs(timing - 1) < 0.0005:
            continue
        bits = []
        if abs(size - 1) >= 0.0005:
            bits.append("new trades like these use %.0f%% of the "
                        "usual amount" % (100 * size))
        if abs(timing - 1) >= 0.0005:
            bits.append("it watches %s before buying"
                        % ("longer" if timing > 1 else "for less time"))
        line = ("%s%s: %s, from %s finished and %s passed-on "
                "checks. %s"
                % (LANE_LABELS.get(lane, lane),
                   " " + tf if tf else "", " and ".join(bits),
                   n.get("learning_taken", "?"),
                   n.get("learning_skipped", "?"), reason))
        changed.append(line)
        lines.append("Changed for similar picks — " + line)
    if not graded and not changed:
        lines.append("Nothing new was graded, so nothing changed.")
    elif not changed:
        lines.append("Nothing in this day's picks says a rule changed.")
    return {"lines": lines, "changed": changed, "lessons": shown,
            "graded_taken": len(taken), "graded_skipped": len(skipped),
            "skipped_would_win": won, "skipped_would_lose": lost}


def _problems(farm, start, end, now, is_today, audit):
    lines = []
    alerts = [r for r in audit if r.get("kind") == "exit_alert"]
    if alerts:
        lines.append("%s needed you: a fake trade's plan said exit, "
                     "nothing was sold, and adding paused."
                     % _plural(len(alerts), "Ask-me-first alert"))
    for r in audit:
        if "error" in str(r.get("kind") or ""):
            lines.append(_plain_error(r.get("reason")))
    checks = _rows(farm, "SELECT * FROM records_audit WHERE kind='check' "
                         "ORDER BY id")  # a broken chain stays loud
    if checks:
        try:
            d = json.loads(checks[-1].get("detail") or "{}")
        except Exception:
            d = {}
        if isinstance(d, dict) and d.get("integrity_ok") is False:
            lines.append("The records check found the database "
                         "damaged. Nothing was removed.")
        if isinstance(d, dict) and d.get("chain", {}).get("plain") \
                and d.get("chain_ok") is False:
            lines.append(d["chain"]["plain"])
        elif isinstance(d, dict) and d.get("chain_ok") is False:
            lines.append("The trading audit chain is broken; nothing "
                         "in it was touched.")
        if isinstance(d, dict) and (d.get("extra_rows")
                                      or d.get("orphan_rows")):
            lines.append("Records check: %s and %s pointing at a "
                         "missing record."
                         % (_plural(d.get("extra_rows") or 0,
                                    "exact copy"),
                            _plural(d.get("orphan_rows") or 0, "row")))
    picks_n = _rows(farm, "SELECT COUNT(*) c FROM dynamic_picks")
    keep_n = _rows(farm, "SELECT COUNT(*) c FROM trade_keepers")
    if picks_n:
        lines.append("Records: %d of %d picks with their own keeper."
                     % (keep_n[0]["c"] if keep_n else 0, picks_n[0]["c"]))
    gaps_saved = _rows(farm, "SELECT * FROM lane_gap_ledger WHERE "
                             "start_ts<? AND (end_ts IS NULL OR end_ts>=?) "
                             "ORDER BY start_ts", (end, start))
    for g in gaps_saved:
        lines.append("%s gap from %s%s." % (
            BEAT_LABELS.get(g["lane"], str(g["lane"]).replace("-", " ").title()),
            clock_text(local_datetime(g["start_ts"]), with_zone=True),
            " to " + local_datetime(g["end_ts"]).strftime(
                "%I:%M %p") + " " + zone_abbrev(
                    local_datetime(g["end_ts"]))
            if g.get("end_ts") else " (still open)"))
    if not is_today:
        if not gaps_saved:
            lines.append("No saved lane gaps for that day (the gap "
                         "ledger keeps them from now on).")
        return lines
    try:
        beats = farm.trading.lane_status(now)
    except Exception:
        beats = _rows(farm, "SELECT * FROM lane_heartbeat")
    recording = True
    try:
        recording = farm.get_setting("trading_recording") == "1"
    except Exception:
        pass
    never, stale, seen_details = [], [], {}
    for b in beats or []:
        label = BEAT_LABELS.get(b.get("lane"), str(b.get("lane") or "A lane"))
        status = str(b.get("status") or "").lower()
        detail = _plain_error(b.get("detail")) if b.get("detail") else ""
        counts = b.get("counts") or {}
        if isinstance(counts, str):
            try:
                counts = json.loads(counts or "{}")
            except Exception:
                counts = {}
        resume = counts.get("resume_ts") or b.get("resume_ts")
        if resume:
            detail = re.sub(r"until [^.;]+", "until " +
                            local_datetime(resume).strftime(
                                "%I:%M %p") + " " + zone_abbrev(
                                    local_datetime(resume)),
                            detail, count=1)
        if not b.get("last_check"):
            never.append(label)
        elif status in ("error", "gap", "paused", "stopped", "off") \
                and start <= b["last_check"] < end:
            seen_details.setdefault(detail or status, []).append(label)
        elif b.get("stale"):
            stale.append("%s (last good check %s ago)"
                         % (label, _age(now - b["last_ok"]))
                         if b.get("last_ok") else label)
        elif b["last_check"] < start:
            stale.append(label + " (no check today)")
    for detail, labels in seen_details.items():
        lines.append("%s: %s" % (", ".join(labels), detail))
    if not recording:
        lines.append("Recording is off, so the price lanes are not "
                     "being checked.")
    else:
        if never:
            lines.append("Never checked yet: %s." % ", ".join(never))
        if stale:
            lines.append("Not fresh: %s." % ", ".join(stale))
    return lines or ["No errors or gaps saved."]


def daily_report(farm, now=None, day=None):
    """The whole report as numbers plus the plain words to show."""
    now = time.time() if now is None else now
    day = _day_of(day, now)
    # Local midnight to local midnight; the computer's own zone,
    # daylight saving and all, decides how long the day was.
    start, end = day_bounds(day)
    inside = lambda ts: ts is not None and start <= ts < end
    lanes = {k: {"key": k, "label": v, "made": 0.0, "lost": 0.0,
                 "net": 0.0, "finished": 0, "taken": 0, "skipped": 0,
                 "note": ""}
             for k, v in LANE_LABELS.items()}

    def finished(key, pnl):
        if pnl is None:
            return
        lanes[key]["finished"] += 1
        if pnl > 0:
            lanes[key]["made"] += float(pnl)
        else:
            lanes[key]["lost"] += abs(float(pnl))

    picks = _rows(farm, "SELECT * FROM dynamic_picks WHERE "
                        "(created>=? AND created<?) OR "
                        "(fill_ts>=? AND fill_ts<?) OR "
                        "(outcome_ts>=? AND outcome_ts<?)",
                  (start, end) * 3)
    for r in picks:
        key = _trade_lane(r)
        # Taken = money really in: a fill, OR an open/settled coin
        # campaign (coin picks keep filled=0 forever).  Skipped, one
        # truth everywhere: refused + no_fill dynamic picks only.
        money_in = bool(r.get("filled")) or (
            r.get("lane") == "coins"
            and r.get("state") in ("open", "settled")
            and r.get("external_id") is not None)
        if money_in and (inside(r.get("fill_ts"))
                         or (r.get("fill_ts") is None
                             and inside(r.get("created")))):
            lanes[key]["taken"] += 1
            if r.get("state") in ("open", "pending"):
                lanes[key]["open"] = lanes[key].get("open", 0) + 1
        if r.get("state") in ("refused", "no_fill") \
                and inside(r.get("created")):
            lanes[key]["skipped"] += 1
        if r.get("state") == "settled" and (
                inside(r.get("outcome_ts"))
                or (r.get("outcome_ts") is None
                    and inside(r.get("created")))):
            finished(key, r.get("pnl"))
    audit = _rows(farm, "SELECT * FROM trading_audit WHERE ts>=? "
                        "AND ts<? ORDER BY id", (start, end))
    lanes["older-test"] = {"key": "older-test",
                           "label": "Older separate test (not in the "
                                    "main total)", "made": 0.0,
                           "lost": 0.0, "net": 0.0, "finished": 0,
                           "taken": 0, "skipped": 0, "note": ""}
    older = 0
    for r in _rows(farm, "SELECT * FROM kalshi_paper WHERE "
                         "(entry_ts>=? AND entry_ts<?) OR "
                         "(exit_ts>=? AND exit_ts<?)", (start, end) * 2):
        older += 1
        if inside(r.get("entry_ts")):
            lanes["older-test"]["taken"] += 1
        if r.get("state") != "open" and inside(r.get("exit_ts")):
            finished("older-test", r.get("pnl"))
    refusals = 0   # legacy audit refusals are not dynamic skipped picks
    campaigns = _rows(farm, "SELECT * FROM spot_campaigns WHERE "
                            "(started>=? AND started<?) OR "
                            "(last_ts>=? AND last_ts<?)",
                      (start, end) * 2)
    for r in campaigns:
        if _rows(farm, "SELECT id FROM dynamic_picks "
                       "WHERE lane='coins' AND external_id=?", (r["id"],)):
            continue            # its pick already speaks for it
        if inside(r.get("started")):
            lanes["coins"]["taken"] += 1
        if r.get("state") == "CLOSED" and inside(r.get("last_ts")):
            finished("coins", float(r.get("cash") or 0)
                     + float(r.get("vault") or 0)
                     - float(r.get("start_money") or 0))
    scans = _rows(farm, "SELECT * FROM arb_scans WHERE ts>=? AND ts<?",
                  (start, end))
    cleared = sum(1 for r in scans if r.get("executable"))
    lanes["gaps"]["skipped"] = len(scans) - cleared
    lanes["gaps"]["checks"], lanes["gaps"]["cleared"] = len(scans), cleared
    for r in _rows(farm, "SELECT * FROM arb_trades "
                         "WHERE ts>=? AND ts<?", (start, end)):
        lanes["gaps"]["taken"] += 1
        if r.get("state") != "OPEN":
            finished("gaps", float(r.get("net") or 0))
    items = [r for r in _rows(farm, "SELECT * FROM money_items")
             if str(r.get("lane") or "").lower() == "templates"]
    changed_packs = [r for r in items
                     if parse_saved_time(r.get("updated")) is not None
                     and local_date(parse_saved_time(r.get("updated")))
                     == day]
    lanes["templates"]["changed"] = len(changed_packs)
    lanes["templates"]["packs"] = len(items)
    income = _rows(farm, "SELECT * FROM income WHERE day=?",
                   (day.isoformat(),))
    for r in income:
        finished("income", r.get("amount"))
    for lane in lanes.values():
        lane["net"] = round(lane["made"] - lane["lost"], 6)
        lane["made"], lane["lost"] = (round(lane["made"], 6),
                                      round(lane["lost"], 6))

    done = [lanes[k] for k in TRADE_LANES + ("gaps",) if lanes[k]["finished"]]
    best = None
    if done:
        top = max(l["net"] for l in done)
        tied = [l for l in done if abs(l["net"] - top) < 1e-9]
        best = tied[0] if len(tied) == 1 else None
        names = " and ".join(l["label"] for l in tied)
        best_text = (("Only %s finished — %s.%s" if len(done) == 1
                      else "Best fake-money lane: %s — %s.%s")
                     % (names, _result(top, sum(l["finished"]
                                                 for l in tied)),
                        " Every fake lane that finished lost money, "
                        "so best here means lost the least."
                        if top < 0 else ""))
    else:
        best_text = ("Best fake-money lane: none yet — no fake trade "
                     "finished.")
    taken = sum(lanes[k]["taken"] for k in TRADE_LANES + ("gaps",))
    skipped = sum(lanes[k]["skipped"] for k in TRADE_LANES)
    learned = _learning(farm, start, end,
                        [r for r in picks if inside(r.get("created"))])
    problems = _problems(farm, start, end, now,
                         day == local_datetime(now).date(), audit)
    empty = not (picks or campaigns or older or refusals or scans or income
                 or changed_packs or learned["graded_taken"]
                 or learned["graded_skipped"]
                 or sum(lanes[k]["taken"] + lanes[k]["finished"]
                        for k in TRADE_LANES))
    label = "%s, %s %d, %d" % (day.strftime("%A"), day.strftime("%B"),
                               day.day, day.year)
    lines = ["Daily report — " + label, ""]
    if empty:
        lines += ["Nothing happened this day: no fake trade was "
                  "taken, skipped or finished, and no real income "
                  "was recorded.", ""]
    lines += ["Trades taken: %d.  Not trades (passed on or could not buy): %d." % (taken, skipped),
              "Fake money and real money stay separate. Made or lost "
              "is finished trades only, fees counted.", "",
              "MADE OR LOST, LANE BY LANE"]
    for k in TRADE_LANES:
        l = lanes[k]
        lines.append("• %s: %s. Taken %d, not trades %d.%s"
                     % (l["label"], _result(l["net"], l["finished"]),
                        l["taken"], l["skipped"],
                        " " + l["note"] if l["note"] else ""))
    lines.append("• %s: %s. Automatic every minute inside the same fake-money "
                 "allowance: %s, %d cleared both fees, slippage and "
                 "margin, %s finished. A check is not a trade."
                 % (lanes["gaps"]["label"],
                    _result(lanes["gaps"]["net"],
                            lanes["gaps"]["finished"]),
                    _plural(len(scans), "price-gap check"), cleared,
                    _plural(lanes["gaps"]["finished"], "fake trade")))
    if older:
        l = lanes["older-test"]
        lines.append("• %s: %s. Taken %d."
                     % (l["label"], _result(l["net"], l["finished"]),
                        l["taken"]))
    if items:
        lines.append("• Templates: %s changed, %s in all. Money "
                     "counts under Real income only when it arrives."
                     % (_plural(len(changed_packs), "pack"),
                        _plural(len(items), "pack")))
    l = lanes["income"]
    if l["finished"]:
        lines.append("• Real income: %s."
                     % _result(l["net"], l["finished"], "entry"))
    lines += ["", best_text, "", "WHAT IT LEARNED OR CHANGED"]
    lines += ["• " + x for x in learned["lines"]]
    truth = {}
    try:
        truth = farm.trading.picks.money_truth(now)
        full = farm.trading.picks.farm_full_status(now)
        lines += ["", "YOUR FAKE MONEY NOW",
                  "• Actually bought $%.2f · waiting to buy $%.2f · "
                  "free cash $%.2f · worth now %s · open trades so far %s. %s"
                  % (truth.get("bought") or 0, truth.get("reserved") or 0,
                     truth.get("cash") or 0,
                     ("$%.2f" % truth["equity"]) if truth.get("equity") is not None else "unknown",
                     ("$%.2f" % truth["unrealized"]) if truth.get("unrealized") is not None else "unknown",
                     full.get("text") or "")]
    except Exception:
        pass
    lines += ["", "ERRORS AND GAPS"]
    lines += ["• " + x for x in problems]
    return {"date": day.isoformat(), "label": label, "start": start,
            "end": end, "lanes": [lanes[k] for k in lanes],
            "by_lane": lanes, "best_lane": best, "best_text": best_text,
            "taken": taken, "skipped": skipped, "learned": learned,
            "errors": problems, "empty": empty,
            "money_truth": truth, "text": "\n".join(lines)}


def save_daily_report(farm, now=None, day=None):
    """Save one day (text + numbers) under memory/reports, so past
    days are read back, not rebuilt.  Idempotent per day."""
    report = daily_report(farm, now=now, day=day)
    root = Path(farm.data_dir) / "memory" / "reports"
    root.mkdir(parents=True, exist_ok=True)
    text_path = root / (report["date"] + ".md")
    json_path = root / (report["date"] + ".json")
    text_path.write_text(report["text"] + "\n", encoding="utf-8")
    json_path.write_text(json.dumps(
        {k: v for k, v in report.items() if k != "by_lane"},
        default=str, indent=1), encoding="utf-8")
    return {"date": report["date"], "path": str(text_path),
            "json": str(json_path), "taken": report["taken"],
            "skipped": report["skipped"], "text": report["text"]}


def past_daily_reports(farm):
    root = Path(farm.data_dir) / "memory" / "reports"
    if not root.is_dir():
        return []
    return [{"date": p.stem, "path": str(p)}
            for p in sorted(root.glob("*.md"), reverse=True)]


def load_daily_report(farm, day):
    root = Path(farm.data_dir) / "memory" / "reports"
    path = root / (str(day)[:10] + ".md")
    if path.exists():
        return {"date": str(day)[:10], "path": str(path), "saved": True,
                "text": path.read_text(encoding="utf-8")}
    return dict(daily_report(farm, day=day), saved=False)


def daily_report_due(farm, now=None):
    """Watcher hook: save yesterday once, and today as it stands."""
    now = time.time() if now is None else now
    today = local_datetime(now).date()
    saved = {r["date"] for r in past_daily_reports(farm)}
    out = []
    yesterday = today - timedelta(days=1)
    if yesterday.isoformat() not in saved:
        out.append(save_daily_report(farm, now=now, day=yesterday))
    out.append(save_daily_report(farm, now=now, day=today))
    return {"saved": [r["date"] for r in out], "reports": out}
