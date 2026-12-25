"""One entries hold, strict proof, paper evidence sizing. Paper only.

Blueprint steps 0/1 (2026-12-15 setup audit), minimal correct slice:

* ``entries_hold`` is the single truth every entry, fill, lot-add,
  buy-back, resize, new campaign, new pick and legacy-rule path
  reads. Held means no new exposure of any kind. Recording, scans,
  grading, records, open-trade monitoring and alerts are not
  entries and keep running; nothing open is force-sold.
  Emergency Stop stays separate and stronger.
* Proof SIZES and RANKS paper capital; it is not a $0-forever
  blocker (you, 2026-12-16: fake money exists to run real-life
  tests now). ``proof_verdict`` stays the strict proven test
  (enough OOS trades, positive expectancy after all costs with its
  lower bound above zero, $/day over the pre-declared bar, beating
  cash and the market baseline). ``paper_capital_verdict`` is what
  entry paths read: proven trades at full size, positive-but-
  unproven smaller, no record smaller still, a thin negative
  record smallest -- and only a benched/retired variant or a
  substantial negative record refuses paper capital outright.
  Every real gate still has to pass in the lanes themselves:
  fresh data, edge after fees, liquidity, timing, caps and each
  trade's own loss plan. No proof is ever invented here.
"""
import json
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_registry(
 variant_id TEXT PRIMARY KEY, lane TEXT, code_hash TEXT,
 parameters TEXT, universe TEXT, timeframe TEXT, latency_model TEXT,
 fee_schedule_version TEXT, data_snapshot_id TEXT, created REAL,
 status TEXT DEFAULT 'shadow');
CREATE TABLE IF NOT EXISTS strategy_proof_records(
 id INTEGER PRIMARY KEY, variant_id TEXT, recorded_ts REAL,
 oos_trades INTEGER, expectancy_after_costs REAL,
 expectancy_lower_bound REAL, expected_dollars_per_day REAL,
 max_drawdown_dollars REAL, worst_loss_dollars REAL,
 beats_cash INTEGER, beats_market_baseline INTEGER,
 data_snapshot_id TEXT, fee_schedule_version TEXT, notes TEXT);
CREATE INDEX IF NOT EXISTS strategy_proof_variant_ts
 ON strategy_proof_records(variant_id, recorded_ts, id);
"""

HOLD_TEXT = ("Entries are held: no new pick, fill, lot, buy-back, "
             "resize or campaign. Recording, grading and watching "
             "open trades keep running; nothing open was sold.")


def ensure_schema(farm):
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('strategy_registry',"
            "'strategy_proof_records')").fetchone()[0]
        if have == 2:
            # Existing database: proof_verdict's newest-record
            # lookup (variant, recorded_ts DESC, id DESC) ran a
            # full scan plus a temp B-tree before this index
            # existed (v2.4.7, audit §2.6; proven with EXPLAIN
            # QUERY PLAN on the 2026-12-18 database copy).
            farm.db.execute(
                "CREATE INDEX IF NOT EXISTS strategy_proof_variant_ts "
                "ON strategy_proof_records(variant_id, recorded_ts, id)")
            return
        # Never executescript here: it commits any open transaction,
        # and the pick batch judges proof inside its own.
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def entries_held(farm):
    return farm.get_setting("entries_hold") == "1"


def hold_reason(farm):
    reason = (farm.get_setting("entries_hold_reason", "") or "").strip()
    return HOLD_TEXT + ((" " + reason) if reason else "")


def _label_seconds(timeframe):
    """Seconds in a saved length label ('15m', '169h', '7d'), or
    None when the label names no length. Only variant naming reads
    this; no gate guesses a market's length from it."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|h|d|w)",
                     str(timeframe or "").strip().lower())
    if not m:
        return None
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600,
                                "d": 86400, "w": 604800}[m.group(2)]


def kalshi_variant_id(asset, timeframe):
    # 2026-12-16: a new directional binary is only entered in its
    # final 24 hours. That changes what a longer-than-a-day market
    # trades, so those lengths are v2 and their old v1 registry,
    # proof and learning rows stay exactly as saved, never mixed
    # in as the same evidence. A market a day or shorter could
    # never be held past that gate, so its strategy did not change
    # and it keeps v1 -- splitting the 15-minute record in two
    # would throw away evidence for nothing.
    seconds = _label_seconds(timeframe)
    version = "v2" if seconds and seconds > 86400 else "v1"
    return "kalshi-%s-normal-curve-%s-%s" % (
        str(asset or "BTC").lower(), timeframe or "unknown", version)


def coin_variant_id(product, strategy, timeframe="1h", version=None):
    # The trend pullback's clock, goal and stop now come from the
    # signal's own timeframe (picks.coin_horizon_plan), not a
    # day-or-two default: a changed strategy, so new campaigns are
    # v2 and v1 records stay their own evidence. ``version`` is
    # only for naming a campaign opened before the change that
    # saved no variant of its own. Other scanner states trade
    # nothing new here and keep their old name.
    if version is None:
        version = ("v2" if str(strategy or "").upper()
                   == "TREND_PULLBACK" else "v1")
    return "coins-%s-%s-%s-%s" % (
        str(product or "").lower(),
        str(strategy or "none").lower(), timeframe or "1h", version)


def _number(farm, key):
    try:
        return float(farm.get_setting(key, "") or "")
    except (TypeError, ValueError):
        return None


def proof_verdict(farm, variant_id, lane=None, timeframe=None):
    """(qualified, plain reason, numbers) for one exact variant.

    Default is shadow: an unregistered variant, a missing bar, a
    benched/retired row or a proof record that misses any number
    all refuse capital. The newest proof record is the one that
    counts, so a decayed retest benches a variant by itself.
    """
    ensure_schema(farm)
    if not variant_id:
        return False, ("Shadow only: this candidate names no "
                       "versioned strategy variant, so no paper "
                       "capital goes in."), {}
    row = farm.one("SELECT * FROM strategy_registry "
                   "WHERE variant_id=?", (str(variant_id),))
    if not row:
        return False, ("Shadow only: strategy %s is not in the "
                       "versioned registry and has no out-of-sample "
                       "proof record, so no paper capital goes in."
                       % variant_id), {"strategy_variant_id": variant_id}
    if lane and row.get("lane") != lane:
        return False, ("Shadow only: strategy %s is registered for "
                       "the %s lane, not %s, so its proof cannot "
                       "unlock this entry." % (variant_id,
                                               row.get("lane"), lane)), {
            "strategy_variant_id": variant_id, "lane": lane}
    if timeframe and row.get("timeframe") != timeframe:
        return False, ("Shadow only: strategy %s is registered at "
                       "%s, not %s, so its proof cannot unlock this "
                       "entry." % (variant_id, row.get("timeframe"),
                                   timeframe)), {
            "strategy_variant_id": variant_id, "lane": lane}
    lane = lane or row.get("lane")
    numbers = {"strategy_variant_id": variant_id, "lane": lane,
               "registry_status": row.get("status")}
    if row.get("status") not in ("shadow", "qualified",
                                 "benched", "retired"):
        return False, ("Shadow only: strategy %s has unknown "
                       "registry status %r." % (variant_id,
                                                row.get("status"))), numbers
    if row.get("status") in ("benched", "retired"):
        return False, ("Shadow only: strategy %s is %s; re-entry "
                       "needs fresh out-of-sample proof, not a "
                       "cooldown." % (variant_id, row["status"])), numbers
    missing = [k for k in ("lane", "code_hash", "universe",
                           "timeframe", "latency_model",
                           "fee_schedule_version", "data_snapshot_id")
               if not row.get(k)]
    try:
        if not json.loads(row.get("parameters") or "{}"):
            missing.append("parameters")
    except (TypeError, ValueError):
        missing.append("parameters")
    if missing:
        return False, ("Shadow only: strategy %s registry row is "
                       "missing %s, so the tested thing cannot be "
                       "tied to the trading thing."
                       % (variant_id, ", ".join(missing))), numbers
    min_trades = _number(farm, "proof_min_oos_trades_%s" % lane)
    min_day = _number(farm, "proof_min_dollars_per_day_%s" % lane)
    if not min_trades or min_trades <= 4 or min_day is None or min_day <= 0:
        return False, ("Shadow only: no pre-declared proof bar is "
                       "typed for the %s lane (minimum out-of-sample "
                       "trades -- never 4 or fewer -- and $/day), "
                       "so nothing in it is "
                       "qualified." % lane), numbers
    proof = farm.one(
        "SELECT * FROM strategy_proof_records WHERE variant_id=? "
        "ORDER BY recorded_ts DESC, id DESC LIMIT 1",
        (str(variant_id),))
    if not proof:
        return False, ("Shadow only: strategy %s is registered but "
                       "has no out-of-sample proof record."
                       % variant_id), numbers
    numbers.update({k: proof.get(k) for k in (
        "oos_trades", "expectancy_after_costs",
        "expectancy_lower_bound", "expected_dollars_per_day",
        "max_drawdown_dollars", "worst_loss_dollars")})
    numbers.update(proof_min_oos_trades=min_trades,
                   proof_min_dollars_per_day=min_day)
    problems = []
    if proof.get("fee_schedule_version") != row["fee_schedule_version"]:
        problems.append("proof used a different fee schedule (%s, "
                        "not %s)" % (proof.get("fee_schedule_version"),
                                     row["fee_schedule_version"]))
    if not proof.get("data_snapshot_id"):
        problems.append("proof names no data snapshot")
    if (proof.get("oos_trades") or 0) < min_trades:
        problems.append("%s out-of-sample trades, under the %g "
                        "pre-declared minimum"
                        % (proof.get("oos_trades"), min_trades))
    if not (proof.get("expectancy_after_costs") or 0) > 0:
        problems.append("expectancy after all costs is not above zero")
    if not (proof.get("expectancy_lower_bound") or 0) > 0:
        problems.append("expectancy lower bound is not above zero")
    if (proof.get("expected_dollars_per_day") or 0) < min_day:
        problems.append("expected $%.2f/day, under the $%.2f/day bar"
                        % (proof.get("expected_dollars_per_day") or 0,
                           min_day))
    if not proof.get("beats_cash"):
        problems.append("it does not beat cash")
    if not proof.get("beats_market_baseline"):
        problems.append("it does not beat the market-price baseline")
    cap = _number(farm, "proof_max_drawdown_dollars_%s" % lane)
    if cap and (proof.get("max_drawdown_dollars") or 0) > cap:
        problems.append("drawdown $%.2f over the $%.2f cap"
                        % (proof["max_drawdown_dollars"], cap))
    if problems:
        return False, ("Shadow only: strategy %s proof does not "
                       "qualify -- %s. No paper capital goes in."
                       % (variant_id, "; ".join(problems))), numbers
    return True, ("Proven variant %s: %s out-of-sample trades, "
                  "expectancy after costs $%.4f (lower bound $%.4f), "
                  "expected $%.2f/day at real capacity."
                  % (variant_id, proof["oos_trades"],
                     proof["expectancy_after_costs"],
                     proof["expectancy_lower_bound"],
                     proof["expected_dollars_per_day"])), numbers


# Evidence size factors for PAPER capital. The lanes already shrink
# size for sample/uncertainty (quarter Kelly, coin quality shrink),
# so these are one gentle step on top, never a second choke and
# never $0 for "unproven": a qualifying coin campaign tested at
# $146-209 still runs at about $110-157 with no record at all.
PAPER_EVIDENCE_FACTORS = {"proven": 1.0, "positive_evidence": 0.85,
                          "unproven": 0.75, "thin_negative": 0.50,
                          "proven_negative": 0.0, "benched": 0.0}
# A negative record this size is evidence against, not noise.
PROVEN_NEGATIVE_MIN_TRADES = 30


def paper_capital_verdict(farm, variant_id, lane=None, timeframe=None):
    """(allowed, plain reason, numbers) for PAPER capital.

    ``numbers`` carries evidence_class, size_factor and proven.
    Unproven, unregistered, thin or under an untyped bar all trade
    smaller if the lane's real gates pass; benched/retired and a
    substantial negative newest record refuse. A registry row for
    another lane is an identity defect and refuses; a timeframe
    difference only drops the class to unproven, because the
    variant id already names what is trading and the lane gates
    judge this length on its own data.
    """
    ensure_schema(farm)
    def out(allowed, cls, why, extra=None):
        numbers = {"strategy_variant_id": variant_id, "lane": lane,
                   "evidence_class": cls,
                   "size_factor": PAPER_EVIDENCE_FACTORS[cls],
                   "proven": cls == "proven"}
        numbers.update(extra or {})
        return allowed, why, numbers
    if variant_id and any(x in str(variant_id).lower() for x in
                          ("cycle_grid", "range_grid", "maker_dip")):
        return out(False, "proven_negative",
                   "Refused: the dip grid is proven negative in "
                   "DUBHUB's own rebuild (maker dip lost 57.3% "
                   "hourly and 91.2% daily even at zero costs; "
                   "adverse selection). No live paper capital, "
                   "lot-add or buy-back; it is not relabelled.")
    if not variant_id:
        return out(True, "unproven",
                   "Unproven: this candidate names no versioned "
                   "strategy variant, so paper size is cut to 75% "
                   "and every real gate still has to pass.")
    row = farm.one("SELECT * FROM strategy_registry "
                   "WHERE variant_id=?", (str(variant_id),))
    if row and lane and row.get("lane") and row["lane"] != lane:
        return out(False, "benched",
                   "Refused: strategy %s is registered for the %s "
                   "lane, not %s; that is the wrong strategy, not "
                   "an unproven one." % (variant_id, row["lane"], lane),
                   {"registry_status": row.get("status")})
    if row and row.get("status") in ("benched", "retired"):
        return out(False, "benched",
                   "Refused: strategy %s is %s; re-entry needs "
                   "fresh out-of-sample proof, not a cooldown."
                   % (variant_id, row["status"]),
                   {"registry_status": row["status"]})
    same_tf = not (row and timeframe and row.get("timeframe")
                   and row["timeframe"] != timeframe)
    if row and same_tf:
        qualified, why, numbers = proof_verdict(
            farm, variant_id, lane, timeframe)
        if qualified:
            return out(True, "proven", why + " Full paper size.",
                       numbers)
    proof = farm.one(
        "SELECT * FROM strategy_proof_records WHERE variant_id=? "
        "ORDER BY recorded_ts DESC, id DESC LIMIT 1",
        (str(variant_id),)) if row and same_tf else None
    if not proof:
        return out(True, "unproven",
                   "Unproven: %s has no out-of-sample proof record "
                   "for this length yet, so paper size is cut to "
                   "75%% and every real gate (fresh data, edge "
                   "after fees, liquidity, timing, caps, its own "
                   "loss plan) still has to pass. Fake money is "
                   "how the record gets built." % variant_id,
                   {"registry_status": (row or {}).get("status")})
    n = int(proof.get("oos_trades") or 0)
    exp = proof.get("expectancy_after_costs")
    extra = {"registry_status": row.get("status"),
             "oos_trades": n, "expectancy_after_costs": exp,
             "expectancy_lower_bound":
             proof.get("expectancy_lower_bound"),
             "expected_dollars_per_day":
             proof.get("expected_dollars_per_day")}
    if exp is not None and exp <= 0 and n >= PROVEN_NEGATIVE_MIN_TRADES:
        return out(False, "proven_negative",
                   "Refused: %s newest record is negative after "
                   "costs ($%.4f a trade over %d out-of-sample "
                   "trades); that is evidence against it, so no "
                   "paper capital until fresh proof changes it."
                   % (variant_id, exp, n), extra)
    if exp is not None and exp <= 0:
        return out(True, "thin_negative",
                   "Thin negative record: %s newest test lost "
                   "after costs over only %d trades, so paper "
                   "size is cut to 50%% and every real gate still "
                   "has to pass." % (variant_id, n), extra)
    if exp:
        return out(True, "positive_evidence",
                   "Positive but not proven: %s made $%.4f a trade "
                   "after costs over %d out-of-sample trades, "
                   "without clearing the strict proof bar, so "
                   "paper size is 85%% of full."
                   % (variant_id, exp, n), extra)
    return out(True, "unproven",
               "Unproven: %s record states no expectancy, so "
               "paper size is cut to 75%%." % variant_id, extra)


def register_variant(farm, variant_id, lane, code_hash, parameters=None,
                     universe="", timeframe="", latency_model="",
                     fee_schedule_version="", data_snapshot_id="",
                     now=None, status="shadow"):
    """Immutable variant row; re-registering the same id refuses."""
    ensure_schema(farm)
    if farm.one("SELECT variant_id FROM strategy_registry "
                "WHERE variant_id=?", (str(variant_id),)):
        raise ValueError("Strategy variant %s already exists; a "
                         "changed strategy is a new version."
                         % variant_id)
    farm.ex("INSERT INTO strategy_registry(variant_id,lane,code_hash,"
            "parameters,universe,timeframe,latency_model,"
            "fee_schedule_version,data_snapshot_id,created,status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (str(variant_id), lane, code_hash,
             json.dumps(parameters or {}, default=str), universe,
             timeframe, latency_model, fee_schedule_version,
             data_snapshot_id, time.time() if now is None else now,
             status))
    return str(variant_id)


def record_proof(farm, variant_id, oos_trades, expectancy_after_costs,
                 expectancy_lower_bound, expected_dollars_per_day,
                 max_drawdown_dollars=None, worst_loss_dollars=None,
                 beats_cash=False, beats_market_baseline=False,
                 data_snapshot_id="", fee_schedule_version="",
                 notes="", now=None):
    """Append one real replay's numbers. Callers own the honesty of
    the replay; this never fills a number in. A lower bound the
    replay did not report stays None, and None never qualifies."""
    ensure_schema(farm)
    return farm.ex(
        "INSERT INTO strategy_proof_records(variant_id,recorded_ts,"
        "oos_trades,expectancy_after_costs,expectancy_lower_bound,"
        "expected_dollars_per_day,max_drawdown_dollars,"
        "worst_loss_dollars,beats_cash,beats_market_baseline,"
        "data_snapshot_id,fee_schedule_version,notes) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(variant_id), time.time() if now is None else now,
         int(oos_trades), float(expectancy_after_costs),
         (None if expectancy_lower_bound is None
          else float(expectancy_lower_bound)),
         float(expected_dollars_per_day), max_drawdown_dollars,
         worst_loss_dollars, 1 if beats_cash else 0,
         1 if beats_market_baseline else 0, data_snapshot_id,
         fee_schedule_version, notes))


def record_per_dollar_proof(farm, variant_id,
                            per_dollar_returns,
                            expected_dollars_per_day,
                            max_drawdown_dollars=None,
                            worst_loss_dollars=None,
                            beats_cash=False,
                            beats_market_baseline=False,
                            data_snapshot_id="",
                            fee_schedule_version="",
                            notes="", now=None):
    """Append one genuine out-of-sample PER-$ proof record --
    the writer the sizing worker's proof path reads.

    ``per_dollar_returns`` is the replay's own measured
    sample: one number per out-of-sample trade, profit per
    $1 staked after fees -- the same unit the sizing worker
    computes from a family's settled live picks.  The
    expectancy recorded is the sample's mean and the lower
    bound is its one-sided Student-t 0.95 bound, computed
    here with the sizing worker's own estimator
    (sizing.t_critical_95), so a per-$ record's bound means
    exactly what a live record's bound means.  The unit is
    stated in the notes with the sizing worker's own marker
    (sizing.PER_DOLLAR_MARKER), so writer and reader agree by
    construction; the per-trade writers (shadow's and
    family_evidence's records) never carry it, because their
    unit is dollars a trade, not per $1, and the sizing
    worker must never read one as the other.

    Callers own the honesty of the sample: it must be a real
    out-of-sample replay or live-forward test of this exact
    variant, after the program's own fees.  This writer
    computes the bound from the sample and nothing else; it
    never fills a number in.  A sample under two has no
    spread and no bound exists -- the same arithmetic the
    live record is judged by -- so it is refused here rather
    than written as a sizing record that could never govern;
    record_proof above remains the writer for the book's
    other units and readers.
    """
    import math

    from .sizing import PER_DOLLAR_MARKER, t_critical_95
    returns = [float(x) for x in per_dollar_returns]
    n = len(returns)
    if n < 2:
        raise ValueError(
            "A per-$ proof record needs at least two measured "
            "out-of-sample returns: a sample of %d has no "
            "spread, so no lower bound exists to record."
            % n)
    mean = sum(returns) / n
    var = sum((x - mean) ** 2 for x in returns) / (n - 1)
    std = math.sqrt(var)
    lower = mean - t_critical_95(n - 1) * std / math.sqrt(n)
    unit = ("Unit: %s -- returns per $1 staked after fees, "
            "measured out of sample; the lower bound is the "
            "one-sided Student-t 0.95 bound of this sample, "
            "computed with the sizing worker's estimator."
            % PER_DOLLAR_MARKER)
    full_notes = ((notes.strip() + " ") if notes else "") + unit
    return record_proof(
        farm, variant_id, n, mean, lower,
        expected_dollars_per_day,
        max_drawdown_dollars=max_drawdown_dollars,
        worst_loss_dollars=worst_loss_dollars,
        beats_cash=beats_cash,
        beats_market_baseline=beats_market_baseline,
        data_snapshot_id=data_snapshot_id,
        fee_schedule_version=fee_schedule_version,
        notes=full_notes, now=now)


def candidate_variant(c):
    """The exact variant a candidate would trade, named by its
    producer or derived the same way the producers name it."""
    if c.get("strategy_variant_id"):
        return c["strategy_variant_id"]
    if c.get("lane") == "kalshi":
        return kalshi_variant_id(c.get("asset"), c.get("timeframe"))
    if c.get("lane") == "coins":
        return coin_variant_id(c.get("symbol"), c.get("strategy"),
                               c.get("timeframe") or "1h")
    return None
