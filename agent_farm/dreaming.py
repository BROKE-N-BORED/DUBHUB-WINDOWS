"""Dreaming: deterministic analysis, proposals only, you approves.

Paper only.  The dynamic book is still reported per lane and
timeframe and the legacy book separately, but a proposal can now
come only from learning.py's exact ledger: one independent outcome
per variant + market/campaign (never grading time -- the old
``_independent`` keyed on group_key + outcome_ts, so different
windows graded together collapsed and one window graded in pieces
multiplied), a candidate fitted on earlier outcomes only, and a
chronological replay on the later unseen ones with the
pre-declared learning bars typed.  Thin, untyped or in-sample-only
evidence proposes extra_edge 0 and says why, with counts.

An approved exact parameter is saved per variant + band in
``dreaming_approved_exact`` and read by ``learning.adjustment_for``
(shown in its ``numbers``); it is never pooled into the old
lane/timeframe ``dreaming_approved`` row.  The strategy-level idea
is also a new shadow variant proposal, never an edit to v1.  No
model decides, sizes, approves or grades: an optional local model
may only summarise facts already computed, after the proposal.
"""
from .timeutil import day_bounds, local_date, local_datetime, saved_stamp, zone_abbrev
from .platform_layer import lock_handle, unlock_handle
import hashlib
import json
import re
import time
from datetime import datetime, time as day_time, timedelta
from pathlib import Path

from .learning import (_row_band, learning_settings, legacy_market_key,
                       propose_shadow_variant, replay_adjustment,
                       sync_ledger)

SCHEMA = """
CREATE TABLE IF NOT EXISTS dreaming_runs(
 fingerprint TEXT PRIMARY KEY, ts REAL, path TEXT,
 settled_count INTEGER, proposal TEXT);
CREATE TABLE IF NOT EXISTS dreaming_approved(
 fingerprint TEXT PRIMARY KEY, ts REAL, lane TEXT, timeframe TEXT,
 parameter TEXT, value REAL, evidence TEXT, path TEXT);
CREATE TABLE IF NOT EXISTS dreaming_approved_exact(
 fingerprint TEXT PRIMARY KEY, ts REAL, variant_id TEXT,
 band_key TEXT, parameter TEXT, value REAL, evidence TEXT,
 path TEXT, proposal_id TEXT);
"""
DEFAULT_AFTER_SETTLEMENTS = 10


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _numbers(row):
    try:
        out = json.loads((row or {}).get("numbers") or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _tf(row):
    n = _numbers(row)
    if n.get("timeframe"):
        return str(n["timeframe"])
    return "15m" if row.get("lane") == "kalshi" else "unknown length"


def _lane_label(lane, tf):
    name = {"kalshi": "Kalshi", "coins": "Coins"}.get(
        lane, str(lane or "Lane").replace("-", " ").title())
    return "%s %s" % (name, tf)


def _money(v):
    v = float(v or 0)
    return "-$%.2f" % abs(v) if v < 0 else "$%.2f" % v


def _independent(rows):
    """One evidence row per market/campaign, latest poll.

    Keyed by lane + rule + timeframe + the market itself (Kalshi
    ticker; coin campaign, else coin + signal bucket), shared
    with learning.legacy_market_key.  Never group_key (one bucket
    for every BTC window), never outcome_ts (grading time), never
    side: same window graded in pieces is one outcome, different
    windows graded in one pass stay many."""
    seen = {}
    for r in rows:
        key = (r.get("lane"), r.get("rule"), _tf(r),
               legacy_market_key(r))
        if key not in seen or (r.get("created") or 0) > \
                (seen[key].get("created") or 0):
            seen[key] = r
    return [seen[k] for k in sorted(seen, key=str)]


def analyze(farm, now=None):
    now = time.time() if now is None else now
    picks = _rows(farm, "SELECT * FROM dynamic_picks ORDER BY id")
    groups = {}
    for r in picks:
        key = (r.get("lane") or "?", _tf(r))
        g = groups.setdefault(key, {
            "lane": key[0], "timeframe": key[1],
            "label": _lane_label(*key), "judged": 0, "settled": [],
            "open": 0, "refused": 0, "no_fill": 0, "graded_skips": [],
            "rules": {}})
        g["judged"] += 1
        g["rules"][r.get("rule")] = g["rules"].get(r.get("rule"), 0) + 1
        if r.get("state") == "settled":
            g["settled"].append(r)
        elif r.get("state") in ("open", "pending"):
            g["open"] += 1
        elif r.get("state") in ("refused", "no_fill"):
            g[r["state"]] += 1
            if r.get("shadow_pnl") is not None:
                g["graded_skips"].append(r)
    for g in groups.values():
        s = g["settled"]
        g["pnl"] = round(sum(r.get("pnl") or 0 for r in s), 4)
        g["fees"] = round(sum((r.get("fee") or 0) +
                              (r.get("exit_fee") or 0) for r in s), 4)
        g["vault"] = round(sum(r.get("vault") or 0 for r in s), 4)
        g["wins"] = sum(1 for r in s if (r.get("pnl") or 0) > 0)
        indep = _independent(g["graded_skips"])
        g["independent_skips"] = indep
        # Calibration on independent graded evidence only.
        ev = [(r, (r.get("pnl") or 0) > 0) for r in s] + \
             [(r, (r.get("shadow_pnl") or 0) > 0) for r in indep]
        ev = [(r, w) for r, w in ev if r.get("calibrated_prob") is not None
              or r.get("model_prob") is not None]
        if ev:
            probs = [float(r.get("calibrated_prob")
                           if r.get("calibrated_prob") is not None
                           else r["model_prob"]) for r, _ in ev]
            g["calibration"] = {
                "n": len(ev), "said_pct": round(100 * sum(probs) / len(probs), 1),
                "won_pct": round(100 * sum(w for _, w in ev) / len(ev), 1),
                "brier": round(sum((p - w) ** 2 for p, (_, w)
                                   in zip(probs, ev)) / len(ev), 4)}
        else:
            g["calibration"] = None
        g["attribution"] = {
            "entry_edge_avg_pct": round(100 * sum(r.get("edge") or 0
                                                  for r in s) / len(s), 2)
            if s else None,
            "fees": g["fees"],
            "fee_eaten": sum(1 for r in s if (r.get("pnl") or 0) <= 0
                             < (r.get("pnl") or 0) + (r.get("fee") or 0)
                             + (r.get("exit_fee") or 0)),
            "exit_fees": round(sum(r.get("exit_fee") or 0 for r in s), 4),
            "exit_proceeds": round(sum(r.get("exit_proceeds") or 0
                                       for r in s), 4),
            "full_stake_losses": sum(
                1 for r in s if r.get("dollars")
                and (r.get("pnl") or 0) <= -0.9 * float(r["dollars"]))}
        g["replay"] = _replay(g)
    legacy = _rows(farm, "SELECT * FROM kalshi_paper")
    refusals = {}
    for r in picks:
        if r.get("state") == "refused" and r.get("reason"):
            # Whole reason, numbers kept: never split on "." (that ate
            # the percent and printed "Edge after fees is -1").
            key = re.sub(r"-?\d+\.\d+%", "X%", str(r["reason"]))[:140]
            refusals[key] = refusals.get(key, 0) + 1
    # Exact ledger, synced locally; no grade is invented and no
    # adjustment is derived here (learning_cycle owns that).
    ledger = sync_ledger(farm, now)
    exact = _rows(farm, "SELECT * FROM learning_outcomes "
                        "ORDER BY variant_id, signal_ts, outcome_key")
    return {"ts": now, "picks": picks, "groups": groups,
            "legacy": legacy, "refusals": refusals, "ledger": ledger,
            "exact": exact,
            "adjustments": _rows(
                farm, "SELECT * FROM learning_adjustments WHERE "
                      "status='active' ORDER BY variant_id, band_key"),
            "settled_count": sum(len(g["settled"]) for g in groups.values()),
            "evidence_count": sum(len(g["settled"])
                                  for g in groups.values())
            + ledger["closed_shadow_taken"]}


def _replay(g):
    """Replay extra edge bars over independent graded skips.

    Units: Kalshi shadow $/ticket; coins return fraction.  Kept =
    recorded edge clears recorded bar + extra."""
    rows = [r for r in g["independent_skips"] if r.get("edge") is not None]
    out = []
    for extra in (0.0, 0.01, 0.02, 0.03, 0.05):
        kept = [r for r in rows if float(r["edge"]) >=
                float(_numbers(r).get("min_edge") or 0) + extra]
        out.append({"extra_edge": extra, "kept": len(kept),
                    "mean": round(sum(r["shadow_pnl"] for r in kept)
                                  / len(kept), 6) if kept else None})
    return out


def _proposal(a, farm):
    """One exact extra-edge proposal, or change nothing by number.

    The band is exact except the edge dimension, because edge is
    the thing under test.  The extra is chosen on the earlier
    outcomes only (best train improvement, smallest extra on a
    tie), the single best train candidate is then judged on the
    later unseen outcomes, and if it fails there, no second
    candidate is shopped for.  Legacy rows never propose."""
    cfg, why = learning_settings(farm)
    closed = [r for r in a["exact"] if r["source_kind"] == "shadow"
              and r["outcome_kind"] == "taken"
              and r["state"] == "closed"
              and r.get("pnl_fraction") is not None]
    refused = ""
    if cfg is not None:
        groups = {}
        for r in closed:
            if r.get("edge") is not None \
                    and r.get("base_edge_bar") is not None:
                groups.setdefault(
                    (r["variant_id"], _row_band(r, exclude=("edge",))),
                    []).append(r)
        best = None
        for (variant, band), rows in sorted(groups.items()):
            rows = sorted(rows, key=lambda r: (r["signal_ts"] or 0,
                                               r["outcome_key"]))
            if len(rows) < cfg["min_independent"] + cfg["min_oos"]:
                continue
            train, oos = rows[:-cfg["min_oos"]], rows[-cfg["min_oos"]:]
            for extra in (0.01, 0.02, 0.03, 0.05):
                replay = replay_adjustment("extra_edge", train,
                                           extra_edge=extra)
                gain = (replay["adjusted_dollars"]
                        - replay["unadjusted_dollars"])
                if gain > 0 and (best is None
                                 or (gain, -extra) > (best[0], -best[1])):
                    best = (gain, extra, variant, band, train, oos, replay)
        if best:
            gain, extra, variant, band, train, oos, train_replay = best
            oos_replay = replay_adjustment("extra_edge", oos,
                                           extra_edge=extra)
            if oos_replay["adjusted_dollars"] \
                    > oos_replay["unadjusted_dollars"]:
                reg = farm.one("SELECT * FROM strategy_registry WHERE "
                               "variant_id=?", (variant,)) or {}
                evidence = (
                    "Walk-forward on the exact ledger for %s, band %s: "
                    "extra_edge %.3f was chosen on %d earlier "
                    "independent outcomes ($%.2f adjusted against "
                    "$%.2f unadjusted after fees), then the %d later "
                    "unseen outcomes replayed $%.2f against $%.2f, "
                    "keeping %d. Sample counts are independent "
                    "markets, never polls or grading times. The "
                    "immutable variant is unchanged; the strategy-"
                    "level idea is a new shadow variant proposal."
                    % (variant, band, extra, len(train),
                       train_replay["adjusted_dollars"],
                       train_replay["unadjusted_dollars"], len(oos),
                       oos_replay["adjusted_dollars"],
                       oos_replay["unadjusted_dollars"],
                       oos_replay["kept"]))
                proposal = propose_shadow_variant(
                    farm, variant,
                    {"extra_edge": extra, "band_key": band,
                     "base": "immutable variant unchanged"},
                    {"train_n": len(train), "oos_n": len(oos),
                     "train_replay": train_replay,
                     "oos_replay": oos_replay}, now=a["ts"])
                return {"lane": train[0]["lane"],
                        "timeframe": reg.get("timeframe") or "unknown",
                        "parameter": "extra_edge", "value": extra,
                        "evidence": evidence, "variant_id": variant,
                        "band_key": band, "train_n": len(train),
                        "oos_n": len(oos),
                        "train_replay": train_replay,
                        "oos_replay": oos_replay,
                        "proposal_id": proposal["proposal_id"],
                        "proposed_variant_id":
                        proposal["proposed_variant_id"]}
            refused = (" The best earlier-data tweak failed on the "
                       "%d unseen outcomes, so it was refused, not "
                       "shopped around." % len(oos))
    g = max(a["groups"].values(), key=lambda x: x["judged"], default=None)
    return {"lane": g["lane"] if g else "kalshi",
            "timeframe": g["timeframe"] if g else "15m",
            "parameter": "extra_edge", "value": 0.0,
            "train_n": 0, "oos_n": 0,
            "closed_shadow_taken": len(closed),
            "evidence": ("No exact band earned a change: %d closed "
                         "independent shadow outcome%s. %s%s "
                         "extra_edge stays 0.000. A short sample is "
                         "not an edge."
                         % (len(closed), "" if len(closed) == 1 else "s",
                            why if cfg is None else
                            "No band had %d independent outcomes with "
                            "a tweak that survived unseen data."
                            % (cfg["min_independent"] + cfg["min_oos"]),
                            refused))}


def memory_status(farm, now=None):
    """Correct memory-screen data: dynamic book, legacy separate."""
    a = analyze(farm, now)
    settled = a["settled_count"]
    pnl = round(sum(g["pnl"] for g in a["groups"].values()), 2)
    windows = _rows(farm, "SELECT COUNT(*) c FROM kalshi_windows")
    n = windows[0]["c"] if windows else 0
    return {"windows": n, "picks": len(a["picks"]), "settled": settled,
            "open": sum(g["open"] for g in a["groups"].values()),
            "pnl": pnl, "legacy_trades": len(a["legacy"]),
            "groups": {g["label"]: {k: g[k] for k in
                                    ("judged", "pnl", "fees", "open")}
                       for g in a["groups"].values()},
            "text": "%d past windows • %d pick%s • %d settled • %s "
                    "after fees (dynamic book; %d older legacy trade%s "
                    "kept separate)" % (
                        n, len(a["picks"]),
                        "" if len(a["picks"]) == 1 else "s", settled,
                        _money(pnl), len(a["legacy"]),
                        "" if len(a["legacy"]) == 1 else "s")}


def dreaming(trading, client=None, model="", now=None):
    farm = trading.farm
    now = time.time() if now is None else now
    with farm.lock:
        farm.db.executescript(SCHEMA)
        farm.db.commit()
    a = analyze(farm, now)
    prop = _proposal(a, farm)
    fingerprint = hashlib.sha256(json.dumps({
        "picks": [[r["id"], r.get("state"), r.get("pnl"),
                   r.get("shadow_pnl")] for r in a["picks"]],
        "exact": [[r["outcome_key"], r["outcome_kind"], r["state"],
                   r.get("pnl")] for r in a["exact"]],
        "proposal": prop}, sort_keys=True, default=str).encode()).hexdigest()
    seen = _rows(farm, "SELECT * FROM dreaming_runs WHERE fingerprint=?",
                 (fingerprint,))
    if seen:
        return Path(seen[0]["path"])   # same evidence, same proposal
    lines = ["# Dreaming report", "",
             "Deterministic pass over the REAL dynamic book first. "
             "Nothing was changed. Local time %s."
             % (local_datetime(now).strftime("%Y-%m-%d %H:%M")
                + " " + zone_abbrev(local_datetime(now))),
             "", "## The book, per lane and timeframe", ""]
    if not a["groups"]:
        lines.append("- No dynamic picks yet.")
    for g in sorted(a["groups"].values(), key=lambda x: x["label"]):
        s = len(g["settled"])
        lines.append(
            "- %s: %d judged, %d settled (%d ahead), %s after %s fees, "
            "vault %s, %d open, %d refused, %d no-fill, %d graded "
            "skips (%d independent windows)."
            % (g["label"], g["judged"], s, g["wins"], _money(g["pnl"]),
               _money(g["fees"]), _money(g["vault"]), g["open"],
               g["refused"], g["no_fill"], len(g["graded_skips"]),
               len(g["independent_skips"])))
        if g["independent_skips"]:
            vals = [r["shadow_pnl"] for r in g["independent_skips"]]
            mean = sum(vals) / len(vals)
            lines.append("  - Skipped shadow mean: %s."
                         % ("%.2f%% return" % (100 * mean)
                            if g["lane"] == "coins"
                            else "%s a ticket" % _money(mean)))
        if g["calibration"]:
            c = g["calibration"]
            lines.append("  - Calibration: model said %.1f%%, won %.1f%% "
                         "of %d independent outcomes (Brier %.4f)."
                         % (c["said_pct"], c["won_pct"], c["n"], c["brier"]))
        at = g["attribution"]
        if s:
            lines.append(
                "  - Entry/exit: entry edge averaged %s%%; fees %s "
                "(exit fees %s, %d fee-eaten); exit proceeds %s; %d "
                "full-stake loss%s."
                % (at["entry_edge_avg_pct"], _money(at["fees"]),
                   _money(at["exit_fees"]), at["fee_eaten"],
                   _money(at["exit_proceeds"]), at["full_stake_losses"],
                   "" if at["full_stake_losses"] == 1 else "es"))
        lines.append("  - Legacy in-sample replay (descriptive "
                     "only, never a proposal): " + "; ".join(
            "+%.3f kept %d mean %s" % (r["extra_edge"], r["kept"],
                                       r["mean"]) for r in g["replay"]))
    legacy_pnl = sum(r.get("pnl") or 0 for r in a["legacy"]
                     if r.get("state") != "open")
    lines += ["", "- Older legacy book, separate and never the headline: "
              "%d trade%s, %s." % (len(a["legacy"]),
                                   "" if len(a["legacy"]) == 1 else "s",
                                   _money(legacy_pnl)),
              "- Risk refusals: " + ("; ".join(
                  "%s x%d" % kv for kv in sorted(
                      a["refusals"].items(), key=lambda kv: -kv[1])[:8])
                  or "none recorded"),
              "", "## Exact learning ledger", "",
              "- %d independent outcomes (%s); %d closed shadow "
              "taken; %d overdue grade%s, none invented."
              % (a["ledger"]["outcomes"],
                 ", ".join("%s %d" % kv for kv in
                           sorted(a["ledger"]["counts"].items()))
                 or "none yet", a["ledger"]["closed_shadow_taken"],
                 a["ledger"]["overdue"]["count"],
                 "" if a["ledger"]["overdue"]["count"] == 1 else "s"),
              "- Active exact adjustments: " + ("; ".join(
                  "%s %s (train %d, unseen %d)"
                  % (r["variant_id"], r["kind"], r["train_n"],
                     r["oos_n"]) for r in a["adjustments"])
                  or "none; too few, untyped, or nothing survived "
                     "unseen data"),
              "", "## Proposal only", "",
              "PROPOSED MEMORY NOTE: %s %s = %.3f. %s"
              % (_lane_label(prop["lane"], prop["timeframe"]),
                 prop["parameter"], prop["value"], prop["evidence"]),
              "PROPOSED PARAMETER: " + json.dumps(
                  dict(prop, fingerprint=fingerprint), sort_keys=True),
              "",
              "No rule changes from this report. your approval "
              "is required; approving lets learning read the exact "
              "structured parameter above, and any strategy-level "
              "idea stays a new shadow variant proposal, never an "
              "edit to the immutable variant. Ask me first and the "
              "proof gate are untouched.", ""]
    if client is not None and model:
        try:
            summary = client.chat(
                model, "Summarize these computed facts in plain words. "
                "Invent no numbers. Promise no profit.", "\n".join(lines))
            if summary:
                lines += ["## Local model summary (explanation only)", "",
                          summary, ""]
        except Exception as e:
            lines += ["Local model summary skipped: %s" % e, ""]
    stamp = local_datetime(now).strftime("%Y%m%d-%H%M%S")
    path = trading.write_memory(
        "dreams/dream-%s-%s.md" % (stamp, fingerprint[:12]),
        "\n".join(lines), "Dreaming Drone", "offline deterministic review")
    farm.ex("INSERT OR IGNORE INTO dreaming_runs(fingerprint,ts,path,"
            "settled_count,proposal) VALUES(?,?,?,?,?)",
            (fingerprint, now, str(path), a["evidence_count"],
             json.dumps(prop, sort_keys=True)))
    for old in _rows(farm, "SELECT id,detail,payload FROM approvals "
                           "WHERE kind='dreaming' AND status='waiting'"):
        detail = str(old.get("detail") or "")
        if re.search(r"= 0\.000\b", detail):
            farm.ex("UPDATE approvals SET status='superseded',"
                    "result='No-change idea; nothing to approve.' "
                    "WHERE id=?", (old["id"],))
    wanted = "%s %s = %.3f" % (_lane_label(prop["lane"],
                                            prop["timeframe"]),
                               prop["parameter"], prop["value"])
    waiting = [r for r in _rows(
        farm, "SELECT id,detail,payload FROM approvals WHERE "
              "kind='dreaming' AND status='waiting'")
        if r.get("payload") == str(path)
        or wanted in str(r.get("detail") or "")]
    # Out-of-band review only (records thread, never the minute
    # price check): a no-change finding is a report line, never an
    # approval you has to clear. Only a real, unseen-data-
    # checked change waits for his click, and Dreaming never
    # places, sizes or grades a trade or edits live rules itself.
    if not waiting and float(prop.get("value") or 0.0):
        farm.ex("INSERT INTO approvals(kind,detail,payload,created) "
                "VALUES('dreaming',?,?,?)",
                ("Dreaming proposes %s %s = %.3f, with replay evidence. "
                 "No rule changes until you approve."
                 % (_lane_label(prop["lane"], prop["timeframe"]),
                    prop["parameter"], prop["value"]), str(path),
                 saved_stamp(now)))
    trading.audit("dream", "Dreaming report written; proposal waits for "
                  "your click.", {"path": str(path),
                                      "fingerprint": fingerprint}, ts=now)
    return path


def apply_dream(trading, path, now=None):
    now = time.time() if now is None else now
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r"PROPOSED MEMORY NOTE: (.+)", text)
    if not m:
        return "That dream report carries no memory note to apply."
    farm = trading.farm
    with farm.lock:
        farm.db.executescript(SCHEMA)
        farm.db.commit()
    pm = re.search(r"PROPOSED PARAMETER: (\{.+)", text)
    if pm:
        try:
            prop = json.loads(pm.group(1))
            fingerprint = prop.get("fingerprint") or hashlib.sha256(
                pm.group(1).encode()).hexdigest()
            if prop.get("variant_id") and prop.get("band_key"):
                # Exact only: pooling this into the old
                # lane/timeframe row would hit every variant.
                farm.ex("INSERT OR REPLACE INTO "
                        "dreaming_approved_exact(fingerprint,ts,"
                        "variant_id,band_key,parameter,value,evidence,"
                        "path,proposal_id) VALUES(?,?,?,?,?,?,?,?,?)",
                        (fingerprint, now, prop["variant_id"],
                         prop["band_key"], prop.get("parameter"),
                         prop.get("value"), prop.get("evidence"),
                         str(path), prop.get("proposal_id")))
                if prop.get("proposal_id"):
                    farm.ex("UPDATE learning_variant_proposals SET "
                            "status='approved',updated=? WHERE "
                            "proposal_id=?", (now, prop["proposal_id"]))
            else:
                farm.ex("INSERT OR REPLACE INTO dreaming_approved"
                        "(fingerprint,ts,lane,timeframe,parameter,"
                        "value,evidence,path) VALUES(?,?,?,?,?,?,?,?)",
                        (fingerprint, now, prop.get("lane"),
                         prop.get("timeframe"), prop.get("parameter"),
                         prop.get("value"), prop.get("evidence"),
                         str(path)))
        except ValueError:
            pass
    playbook = trading.memory / "bases" / "trading" / "playbook.md"
    old = playbook.read_text(encoding="utf-8") if playbook.exists() else ""
    body = old.split("\n\n", 1)[-1] if old.startswith("Version:") else old
    if m.group(1).strip() not in body:
        trading.write_memory(
            "bases/trading/playbook.md",
            body.rstrip() + "\n- " + m.group(1).strip() + "\n",
            "Librarian Drone", "you approved a Dreaming note")
    trading.audit("memory", "Librarian applied your approved "
                  "Dreaming note; learning can now read it.")
    return ("Approved note added to the trading playbook and its "
            "structured parameter saved for learning to read. No rule "
            "changed directly.")


def approved_learning_adjustments(farm, lane=None, timeframe=None):
    """Legacy pooled row, kept for the old picks path: latest
    approved value per lane/tf, nothing approved means 0.0.
    Exact variant + band approvals are in ``exact`` and are read
    for a candidate only through learning.adjustment_for, never
    pooled into this extra_edge."""
    rows = _rows(farm, "SELECT * FROM dreaming_approved ORDER BY ts")
    out = {"extra_edge": 0.0, "items": [],
           "exact": _rows(farm, "SELECT * FROM dreaming_approved_exact "
                                "ORDER BY ts")}
    for r in rows:
        if lane and r.get("lane") != lane:
            continue
        if timeframe and r.get("timeframe") not in (timeframe, None):
            continue
        out["items"].append(r)
        if r.get("parameter") == "extra_edge":
            out["extra_edge"] = float(r.get("value") or 0)
    return out


def dreaming_due(farm, now=None):
    now = time.time() if now is None else now
    with farm.lock:
        farm.db.executescript(SCHEMA)
        farm.db.commit()
    last = _rows(farm, "SELECT * FROM dreaming_runs ORDER BY ts DESC "
                       "LIMIT 1")
    settled = _rows(farm, "SELECT COUNT(*) c FROM dynamic_picks WHERE "
                          "state='settled'")
    shadow = _rows(farm, "SELECT COUNT(*) c FROM shadow_picks WHERE "
                         "state='closed'")
    n = ((settled[0]["c"] if settled else 0)
         + (shadow[0]["c"] if shadow else 0))
    try:
        after = int(farm.get_setting("dreaming_after_settlements", "")
                    or DEFAULT_AFTER_SETTLEMENTS)
    except ValueError:
        after = DEFAULT_AFTER_SETTLEMENTS
    if not last:
        return {"due": n > 0, "why": "never run" if n else "no settlements",
                "settled": n}
    day = local_datetime(now).date()
    midnight = day_bounds(day)[0]
    nightly = last[0]["ts"] < midnight
    enough = n - (last[0].get("settled_count") or 0) >= after
    return {"due": bool(nightly or enough),
            "why": "nightly" if nightly else
            "%d new settlements" % after if enough else "not due",
            "settled": n, "last": last[0]["ts"]}


def run_dreaming_if_due(trading, now=None):
    """Watcher-cycle hook: nightly or after N settlements, local
    only, fingerprint-deduped.  Returns path dict or None."""
    due = dreaming_due(trading.farm, now)
    if not due["due"]:
        return None
    return {"ran": True, "why": due["why"],
            "path": str(dreaming(trading, now=now))}


def ensure_memory_scopes(memory, leads=(), lanes=("kalshi-15m",
                                                  "kalshi-longer",
                                                  "coins", "gaps")):
    root = Path(memory)
    made = []
    for rel in (["leads/" + str(x) for x in leads] +
                ["lanes/" + str(x) for x in lanes] +
                ["bases/trading", "bases/eyes", "bases/memory",
                 "reports", "dreams", "transcripts", "rules", "hive"]):
        p = root / rel
        if not p.exists():
            made.append(rel)
        p.mkdir(parents=True, exist_ok=True)
    return made


def append_transcript(path, text, now=None, max_bytes=1048576):
    """Locked append with size rotation; no torn lines, no endless
    file.  Rotated files keep their local stamp."""
    now = time.time() if now is None else now
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(path) + ".lock", "a+", encoding="utf-8")
    try:
        lock_handle(lock)
        if path.exists() and path.stat().st_size >= max_bytes:
            stamp = local_datetime(now).strftime("%Y%m%d-%H%M%S")
            path.replace(path.with_name(
                "%s-%s%s" % (path.stem, stamp, path.suffix)))
        with open(path, "a", encoding="utf-8") as f:
            f.write("- %s %s\n" % (
                saved_stamp(now),
                str(text).replace("\n", " ")))
    finally:
        unlock_handle(lock)
        lock.close()
    return path
