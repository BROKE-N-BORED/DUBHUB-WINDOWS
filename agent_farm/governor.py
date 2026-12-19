"""A sizing governor for each lane: pauses and tapers, never a
fixed daily-loss stop -- and no hard-coded governing numbers.

What this is, in plain words: before a lane's picks are sized,
this module looks at that lane's own graded record and answers
three questions -- how good are its graded chances compared with
the market's own price, how far has it fallen from its best
point, and has it just lost several in a row.  The answers set
one fraction (how much of the allowance a full-strength pick may
use), one taper multiplier (how much that fraction shrinks while
the lane is in a drawdown), and, in two narrow cases, a pause.

Joshua's governor principle (2026-12-19): every governing value
is a worker's decision based on factual analytical data, set to
whatever the data says is best -- hard-coded bars, caps, steps
and ranges are defects.  So the numbers that govern here (the
fraction floor and ceiling, the skill that earns the ceiling,
the taper's depth and floor, the cooldown's streak and length,
the lockout's skill bar and drawdown bar) are NOT constants:
each lane has a GovernorAnalyst that computes them from that
lane's own record -- its finished picks and its graded chances
-- and SETS them, recording every change with before/after
values and the evidence in the shared ``allocation_adjustments``
record.  The values this module shipped with survive only as
PRIORS: the starting values a lane uses before its own record
indicates anything better, named as priors below.  The formulas
that turn a lane's current record into a fraction, a multiplier
and a pause are the mechanism; every number inside them is the
analyst's, per lane.

The pattern is the protections idea -- rest a lane that is
hurting, shrink it while it recovers, let it earn size back --
with no calendar in it at all:

* There is NO daily-loss stop anywhere in this module and no
  calendar-day logic of any kind.  A lane that lost heavily
  today but is barely below its peak, with graded chances still
  beating the market price, is not paused.  Only the three
  protections below can pause or shrink a lane, and each one
  lifts by itself when the record it reads has changed.
* A short cooldown after a losing streak, measured from the
  streak's own last loss, not from midnight.  How long a streak
  and how long a rest are the lane's own record's answers: the
  streak length after which its next picks kept losing, and
  how long its own past rests lasted before it won again.
* A drawdown taper: the deeper the fall from the lane's peak
  (as a share of the whole allowance), the smaller the size,
  shrinking smoothly with no cliff edge.  The depth at which
  the taper bottoms out is the deepest drawdown the lane has
  itself recovered from; the floor it bottoms at is the one
  its own equity curve says would have served it best.
* A lockout only when two things are true together: the lane's
  graded chances are running worse than the market's own price
  by more than the record's own noise (the skill bar is the
  standard error of the lane's own skill estimate, computed
  from its chances -- a small record has a wide bar and cannot
  lock a lane out on a fluke), AND the drawdown is past the
  deepest fall the lane has itself recovered from.  Either one
  alone pauses nothing.

Everything here is derived, never latched.  ``governor_state``
is only a cache of the last answer, rewritten on each
evaluation; the truth is always recomputed from the finished
picks and the graded chances, so a protection lifts the moment
the record says it should, with nothing to clear by hand.  The
learned governing values live in ``governor_params``; the live
read path (``params_for`` with create=False) never writes, so
a pick batch can read them inside its one commit.

Sizing rules this module carries: the fractional Kelly
fraction, a curve between the analyst's floor and ceiling by
graded skill. The per-trade and event-group bounds are NOT
here: they are learned per platform in allocation.py. The
Kelly fraction from here feeds calibrated chances only -- the
caller must pass the calibrated chance, never the raw model
chance; this module cannot see the pick, so it documents the
rule instead of enforcing it.

Paper only, like the rest of the farm.  No network, no orders:
this module reads the farm's own tables and writes its cache,
its learned parameters and its adjustment records.
"""
import json
import math
import statistics
import time

# The lanes the governor judges, each on its own record only.
LANES = ("kalshi", "polymarket", "coins")

# PRIORS -- the values a lane starts from before its own record
# indicates anything better. Every one of them is owned by the
# GovernorAnalyst below and moves, per lane, to whatever that
# lane's record computes as best. They are starting points,
# not governing constants: the analyst replaces them from
# evidence and records the change. FRACTION_FLOOR doubles as
# the no-governor fallback the pick chain reads directly.
FRACTION_FLOOR = 0.10          # prior fractional Kelly floor, x
PRIOR_FRACTION_MAX = 0.25      # prior fractional Kelly ceiling, x
PRIOR_SKILL_FULL = 0.10        # prior skill that earns the max
PRIOR_TAPER_FULL = 0.10        # prior drawdown at the deepest taper
PRIOR_TAPER_FLOOR = 0.4        # prior deepest taper multiplier
PRIOR_COOLDOWN_LOSSES = 3      # prior streak that starts a cooldown
PRIOR_COOLDOWN_SECONDS = 1800  # prior cooldown: 30 minutes
PRIOR_LOCKOUT_SKILL = -0.02    # prior lockout skill bar
PRIOR_LOCKOUT_DRAWDOWN = 0.05  # prior lockout drawdown bar

# BACKSTOP cadence only (events.py): the review's real trigger
# is new graded evidence landing, which runs it on the event
# with this throttle bypassed. The cadence only catches
# evidence that arrived without an event; it governs no value.
REVIEW_THROTTLE = 600

PRIORS = {
    "fraction_floor": FRACTION_FLOOR,
    "fraction_max": PRIOR_FRACTION_MAX,
    "skill_full": PRIOR_SKILL_FULL,
    "taper_full": PRIOR_TAPER_FULL,
    "taper_floor": PRIOR_TAPER_FLOOR,
    "cooldown_losses": PRIOR_COOLDOWN_LOSSES,
    "cooldown_seconds": PRIOR_COOLDOWN_SECONDS,
    "lockout_skill": PRIOR_LOCKOUT_SKILL,
    "lockout_drawdown": PRIOR_LOCKOUT_DRAWDOWN,
}
INT_PARAMS = ("cooldown_losses", "cooldown_seconds")

SCHEMA = """
CREATE TABLE IF NOT EXISTS governor_state(
 lane TEXT PRIMARY KEY, updated_ts REAL, fraction REAL,
 multiplier REAL, blocked INTEGER, reason TEXT, skill REAL,
 samples INTEGER, drawdown REAL);
CREATE TABLE IF NOT EXISTS governor_params(
 lane TEXT NOT NULL, param TEXT NOT NULL, value REAL,
 updated_ts REAL, version INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(lane, param));
CREATE TABLE IF NOT EXISTS governor_reviews(
 id INTEGER PRIMARY KEY, ts REAL, lane TEXT, plain TEXT,
 evidence TEXT);
"""


def ensure_schema(farm):
    """Create the cache and parameter tables if missing.  Safe
    to call on every evaluation: the state table is a derived
    cache, so losing it would lose nothing -- the next
    evaluation rewrites it. Statements run one at a time
    through the connection (never executescript), so the call
    joins a caller's open transaction exactly like the state
    write in ``evaluate`` does."""
    with farm.lock:
        was = farm.db.in_transaction
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                farm.db.execute(stmt)
        if not was:
            farm.db.commit()


def _num(value):
    try:
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _exists(farm, table):
    try:
        return bool(farm.one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name=?", (table,)))
    except Exception:
        return False


def _allowance(farm):
    """The whole the governor measures drawdown against: the
    account's recorded allowance (the dyn_allowance setting the
    money setup wrote). If that setting is missing or unreadable,
    the fallback is the account's own real recorded money -- the
    worth the money ledger itself states (money.unified_money)
    -- never an invented number. If neither record states a
    whole, this returns None and the governor SKIPS (see
    protection/evaluate): a records_failure alert fires and the
    reason is recorded, rather than a drawdown share being
    computed against a made-up 1000."""
    value = None
    try:
        value = _num(farm.get_setting("dyn_allowance", ""))
    except Exception:
        value = None
    if value and value > 0:
        return value
    try:
        from . import money
        worth = _num((money.unified_money(farm.db) or {}).get(
            "worth"))
    except Exception:
        worth = None
    return worth if worth and worth > 0 else None


ALLOWANCE_MISSING_REASON = (
    "Governor skipped: the account's allowance is not recorded "
    "and its money ledger states no whole to measure drawdown "
    "against, so no governing value was judged and nothing was "
    "sized against an invented number.")


def _note_allowance_missing(farm, lane, now):
    """The records_failure EVENT for a skipped governor: fires
    on the transition into the skipped state only (the lane's
    saved governor_state row is the record), so a standing
    missing allowance alerts once, not on every evaluation."""
    try:
        prev = farm.one("SELECT reason FROM governor_state "
                        "WHERE lane=?", (str(lane or ""),))
    except Exception:
        prev = None
    if prev and (prev.get("reason") or "").startswith(
            "Governor skipped:"):
        return
    try:
        from . import events
        events.emit_alert(
            farm, events.RECORDS_FAILURE,
            "The governor for %s skipped: the account's "
            "allowance (dyn_allowance) is missing or unreadable "
            "and the money ledger states no whole either. No "
            "governing value was judged against an invented "
            "number." % (lane,),
            "governor.evaluate", platform=None,
            payload={"lane": str(lane or "")}, now=now)
    except Exception:
        pass


def params_for(farm, lane, create=True):
    """This lane's governing values: the analyst's learned
    values where the record has set them, the PRIORS where it
    has not. With create=False the call is strictly read-only
    -- no schema, no seed rows, no commit -- which is the only
    form the live evaluation path may use inside a pick batch.
    With create=True, missing parameters are seeded at their
    priors (version 1) so the analyst has rows to move."""
    lane = str(lane or "")
    if not create:
        if not _exists(farm, "governor_params"):
            return dict(PRIORS)
        rows = farm.q("SELECT param,value FROM governor_params "
                      "WHERE lane=?", (lane,)) or []
        stored = {r["param"]: _num(r["value"]) for r in rows}
        return {k: (stored.get(k) if stored.get(k) is not None
                    else v) for k, v in PRIORS.items()}
    ensure_schema(farm)
    rows = farm.q("SELECT param,value FROM governor_params "
                  "WHERE lane=?", (lane,)) or []
    stored = {r["param"]: _num(r["value"]) for r in rows}
    missing = [k for k in PRIORS if stored.get(k) is None]
    if missing:
        with farm.lock:
            was = farm.db.in_transaction
            for k in missing:
                farm.db.execute(
                    "INSERT OR IGNORE INTO governor_params(lane,"
                    "param,value,updated_ts,version) "
                    "VALUES(?,?,?,?,1)", (lane, k, PRIORS[k], 0.0))
                stored[k] = PRIORS[k]
            if not was:
                farm.db.commit()
    return {k: stored[k] for k in PRIORS}


def _lane_keys(lane):
    """(sample lane, pick lanes) for one governor lane.

    Graded chances are filed under one lane name per platform:
    the short-window lane's samples cover both its live and its
    shadow picks (the same mapping the band calibration uses),
    so both pick lanes count as that lane's finished record too.
    Every other lane is exactly itself -- one platform's record
    never judges another."""
    lane = str(lane or "")
    if lane in ("kalshi", "shadow-kalshi"):
        return "kalshi", ("kalshi", "shadow-kalshi")
    return lane, (lane,)


def _finished_picks(farm, lane):
    """Finished picks for one lane, oldest first.

    Finished means settled or closed with a real result recorded
    (pnl is not null); a pick still open, refused or never filled
    says nothing about how the lane has done and is left out.
    Order is by when the result landed, falling back to when the
    pick was made for old rows that never recorded it."""
    _sample_lane, pick_lanes = _lane_keys(lane)
    if not _exists(farm, "dynamic_picks"):
        return []
    marks = ",".join("?" * len(pick_lanes))
    try:
        rows = farm.q(
            "SELECT * FROM dynamic_picks WHERE lane IN (%s) "
            "AND state IN ('settled','closed') AND pnl IS NOT NULL "
            "ORDER BY COALESCE(outcome_ts, created), id" % marks,
            pick_lanes) or []
    except Exception:
        return []
    return rows


def _pick_ts(row):
    return _num(row.get("outcome_ts")) or _num(row.get("created")) or 0.0


def _pick_cost(row):
    """What one finished pick actually put at risk, in dollars:
    contracts filled at their average price plus the entry fee,
    falling back to the dollars recorded for the pick -- the
    same accounting allocation.py's outcome stats use, so every
    worker reads a pick's cost the same way."""
    filled = _num(row.get("filled")) or 0.0
    avg = _num(row.get("avg_price"))
    if filled and avg is not None:
        return filled * avg + (_num(row.get("fee")) or 0.0)
    return _num(row.get("dollars")) or 0.0


def _brier(samples):
    """Mean squared miss of a set of graded chances, in the Up
    view: (chance said - what happened) squared, averaged.  Lower
    is better; a coin-flip chance on every outcome scores 0.25."""
    if not samples:
        return None
    return sum((float(s["prob_up"]) - int(s["won_up"])) ** 2
               for s in samples) / len(samples)


def _window(farm, lane, now):
    """(model rows, market rows) of the lane's CURRENT RUN of
    graded chances, strictly before ``now``.

    The window is the record's own, not a fixed sample count:
    walk the merged timeline of both sides' misses and follow
    the model's cumulative edge over the market price -- the
    running sum of (market miss - model miss). The current run
    starts where the previous leg of that curve began: at the
    earlier of the last time the curve set a new peak and the
    last time it set a new trough (a curve that has only ever
    moved one way has no previous leg, and its whole length is
    the current run). Skill is judged over the
    present leg and the one before it, so a lane is neither
    judged forever on an old era nor re-judged from scratch on
    a handful of chances after every turn. There is no minimum
    count and no cap: a short run reports a verdict with a wide
    noise bar (the lockout reads that bar), and a long one a
    narrow one."""
    sample_lane, _pick_lanes = _lane_keys(lane)
    try:
        from .learning import calibration_samples
        samples = calibration_samples(farm, now)
    except Exception:
        samples = []
    usable = [s for s in samples or []
              if s.get("lane") == sample_lane
              and s.get("prob_up") is not None
              and _num(s.get("prob_up")) is not None
              and _num(s.get("ts")) is not None
              and float(s["ts"]) < now]
    model = sorted((s for s in usable if s.get("source") == "model"),
                   key=lambda s: float(s["ts"]))
    market = sorted((s for s in usable if s.get("source") == "market"),
                    key=lambda s: float(s["ts"]))
    if not model:
        return [], market
    # Merged walk: cumulative edge D(t). Rows at the same ts are
    # applied together before the extrema are read.
    events = []
    for s in model:
        events.append((float(s["ts"]), 0,
                       -((float(s["prob_up"]) - int(s["won_up"])) ** 2)))
    for s in market:
        events.append((float(s["ts"]), 1,
                       (float(s["prob_up"]) - int(s["won_up"])) ** 2))
    events.sort(key=lambda e: (e[0], e[1]))
    total = 0.0
    peak = 0.0
    trough = 0.0
    peak_ts = None
    trough_ts = None
    i = 0
    while i < len(events):
        ts = events[i][0]
        while i < len(events) and events[i][0] == ts:
            total += events[i][2]
            i += 1
        if total > peak:
            peak = total
            peak_ts = ts
        if total < trough:
            trough = total
            trough_ts = ts
    # The run starts at the earlier of the two extrema -- but
    # only when the curve has actually turned both ways. A
    # record that has only ever risen (or only ever fallen) has
    # no previous leg, and its whole length is the current run.
    if peak_ts is not None and trough_ts is not None:
        start_ts = min(peak_ts, trough_ts)
        model = [s for s in model if float(s["ts"]) > start_ts]
    if model:
        start = min(float(s["ts"]) for s in model)
        market = [s for s in market if float(s["ts"]) >= start]
    else:
        market = []
    return model, market


def _skill(farm, lane, now):
    """(skill, model samples used, brier_model, brier_market)
    for one lane, over its current run of graded chances (see
    ``_window``).

    Skill is how much better the model's graded chances scored
    than the market's own prices on the same record:
    (market miss - model miss) / market miss, so +0.10 means the
    model's chances missed 10 percent less than the price did,
    and a negative number means the price was the better judge.
    The market side is the market prices inside the model
    window's own stretch of time, so the two are compared over
    one run, never over different eras. With no graded chances
    in the current run there is no verdict at all -- skill is
    None, which never locks a lane out and never raises its
    fraction above the floor."""
    model, market = _window(farm, lane, now)
    if not model:
        return None, 0, None, None
    brier_model = _brier(model)
    brier_market = _brier(market)
    if not brier_market:
        return None, len(model), brier_model, brier_market
    skill = (brier_market - brier_model) / brier_market
    return round(skill, 6), len(model), brier_model, brier_market


def _skill_noise(farm, lane, now):
    """The standard error of the lane's skill estimate, from the
    record's own spread: the two sides' miss variances over the
    current run's counts, in skill units (Welch's form -- no
    pairing of individual chances is assumed). None when either
    side has fewer than two chances in the run, because a single
    chance has no spread to read. This is the lockout's bar: a
    lane is worse than the price only when its skill is below
    zero by more than this much noise."""
    model, market = _window(farm, lane, now)
    if len(model) < 2 or len(market) < 2:
        return None
    brier_market = _brier(market)
    if not brier_market:
        return None

    def _var(rows):
        vals = [(float(s["prob_up"]) - int(s["won_up"])) ** 2
                for s in rows]
        mean = sum(vals) / len(vals)
        return sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)

    se = math.sqrt(_var(model) / len(model)
                   + _var(market) / len(market)) / brier_market
    return round(se, 6)


def lane_metrics(farm, lane, now=None):
    """One lane's record, recomputed from the truth: graded
    skill, drawdown from its peak, straight losses, and the plain
    totals.  Reads only; writes nothing.

    Drawdown is the fall from the best point the lane's finished
    results ever reached to where they stand now, as a share of
    the whole allowance -- so a lane that won back its losses has
    no drawdown, however much it lost on the way down, and a lane
    that lost heavily in total but sits near its peak has only a
    small one."""
    now = time.time() if now is None else float(now)
    skill, samples, brier_model, brier_market = _skill(farm, lane, now)
    allowance = _allowance(farm)
    rows = _finished_picks(farm, lane)
    total = 0.0
    peak = 0.0
    for row in rows:
        total += float(row["pnl"])
        peak = max(peak, total)
    drawdown_dollars = peak - total
    newest_first = sorted(rows, key=lambda r: (_pick_ts(r), r.get("id") or 0),
                          reverse=True)
    streak = 0
    streak_loss_ts = []
    for row in newest_first:
        if float(row["pnl"]) < 0:
            streak += 1
            streak_loss_ts.append(_pick_ts(row))
        else:
            break
    return {
        "lane": str(lane or ""), "now": now,
        "skill": skill, "samples": samples,
        "brier_model": None if brier_model is None
        else round(brier_model, 6),
        "brier_market": None if brier_market is None
        else round(brier_market, 6),
        "allowance": allowance,
        "allowance_missing": allowance is None,
        "drawdown": (None if allowance is None else
                     round(drawdown_dollars / allowance, 6)),
        "drawdown_dollars": round(drawdown_dollars, 6),
        "consecutive_losses": streak,
        "streak_loss_ts": streak_loss_ts,
        "third_loss_ts": streak_loss_ts[2]
        if len(streak_loss_ts) >= 3 else None,
        "n_finished": len(rows),
        "net_pnl": round(total, 6),
    }


def _fraction_for(skill, blocked, params):
    """The fractional Kelly fraction for a skill verdict: the
    analyst's floor, rising smoothly to the analyst's ceiling as
    skill reaches the analyst's full-skill mark, and 0 while a
    protection has the lane paused.  A lane with no verdict yet,
    or a verdict at or below the market's own price, sits at the
    floor -- until a protection (not a weak record alone) pauses
    it."""
    if blocked:
        return 0.0
    floor = float(params["fraction_floor"])
    if skill is not None and skill > 0:
        return round(floor + (float(params["fraction_max"]) - floor)
                     * min(1.0, skill / float(params["skill_full"])),
                     6)
    return floor


def kelly_fraction(farm, lane, now=None):
    """This lane's Kelly fraction right now: the governor
    analyst's floor at the bottom, up to its ceiling when the
    lane's graded chances beat the market price by the lane's
    own full-skill mark, and 0.0 while a protection has it
    paused. On a fresh farm the analyst has not moved anything
    and the priors answer (0.10 floor, 0.25 ceiling).

    This is the ONLY Kelly fraction source once the pick chain is
    wired to the governor.  The fraction feeds calibrated chances
    only -- the caller sizes from the calibrated chance, never
    the raw model chance; the governor reads the graded record,
    not the pick in hand, so that rule is the caller's to keep
    and is stated here so nobody wires it to the raw number."""
    now = time.time() if now is None else float(now)
    verdict = protection(farm, lane, now)
    metrics = verdict["metrics"]
    params = params_for(farm, lane, create=False)
    return _fraction_for(metrics["skill"], verdict["blocked"], params)


def protection(farm, lane, now=None):
    """The protections for one lane: a taper multiplier, and a
    pause only for the cooldown or the lockout described in the
    module docstring.  Returns multiplier, blocked, reason and
    cooldown_until (None when no cooldown is running). Every
    threshold in the decision is the lane's learned governing
    value (``params_for``), set by its analyst from its record.

    Nothing here reads a calendar: there is no daily-loss stop,
    no today, no midnight.  A cooldown is measured from the
    streak's own last loss and ends after the lane's learned
    rest; a lockout lasts exactly as long as the graded record
    and the drawdown both still say it should."""
    now = time.time() if now is None else float(now)
    params = params_for(farm, lane, create=False)
    metrics = lane_metrics(farm, lane, now)
    drawdown = metrics["drawdown"]
    if drawdown is None:
        # No recorded whole exists to measure a drawdown share
        # against (see _allowance): the governor SKIPS this
        # lane -- fraction 0 through the blocked path, the
        # reason recorded in the state row, and a
        # records_failure alert on the transition (evaluate).
        return {"multiplier": 1.0, "blocked": True,
                "skipped": True, "reason": ALLOWANCE_MISSING_REASON,
                "cooldown_until": None, "metrics": metrics}
    taper_full = float(params["taper_full"])
    taper_floor = float(params["taper_floor"])
    if drawdown <= 0.0 or taper_full <= 0:
        multiplier = 1.0
    elif drawdown >= taper_full:
        multiplier = taper_floor
    else:
        multiplier = round(
            1.0 - (1.0 - taper_floor) * drawdown / taper_full, 6)
    blocked = False
    reasons = []
    cooldown_until = None
    need = int(params["cooldown_losses"])
    streak_ts = metrics["streak_loss_ts"]
    if need >= 1 and len(streak_ts) >= need:
        # The rest is measured from the loss that COMPLETED the
        # streak (the need-th oldest of the current streak).
        anchor = streak_ts[need - 1]
        cooldown_until = anchor + float(params["cooldown_seconds"])
        if now < cooldown_until:
            blocked = True
            reasons.append(
                "Cooldown: %d straight losses, so this lane rests "
                "until %s (its learned rest of %d seconds after "
                "loss number %d of the streak); it resumes by "
                "itself then, no daily-loss stop is involved" % (
                    metrics["consecutive_losses"],
                    time.strftime("%I:%M %p",
                                  time.localtime(cooldown_until)),
                    int(params["cooldown_seconds"]), need))
        else:
            cooldown_until = None
    skill = metrics["skill"]
    if skill is not None and skill <= float(params["lockout_skill"]) \
            and drawdown > float(params["lockout_drawdown"]):
        blocked = True
        reasons.append(
            "Locked out: this lane's graded chances are running "
            "worse than the market price by more than its own "
            "record's noise (skill %+.3f, the bar is %+.3f) and "
            "the drawdown is past the deepest fall this lane has "
            "itself recovered from (%.1f%% of the allowance below "
            "its peak); it lifts by itself when the graded record "
            "improves" % (skill, float(params["lockout_skill"]),
                          100 * drawdown))
    if not blocked and multiplier < 1.0:
        reasons.append(
            "Drawdown taper: %.1f%% of the allowance below its "
            "peak, so size is at %.0f%% until the record recovers"
            % (100 * drawdown, 100 * multiplier))
    return {"multiplier": multiplier, "blocked": blocked,
            "reason": " ".join(reasons), "cooldown_until": cooldown_until,
            "metrics": metrics}


def _plain(lane, fraction, multiplier, blocked, reason, metrics):
    """One plain-English sentence for a screen, naming the lane,
    the size it gets, and the one fact that decided it."""
    name = str(lane or "This lane").title()
    if blocked:
        return "%s is paused: %s" % (name, reason)
    if metrics["skill"] is None:
        return ("%s sizes at the %.2fx floor (%.0f%% of its full "
                "size after the taper) because its graded record "
                "is still too small to judge" % (
                    name, fraction, 100 * multiplier))
    if metrics["skill"] > 0:
        return ("%s sizes at %.2fx because its graded chances beat "
                "the market price (skill %+.3f over %d chances), "
                "at %.0f%% of full size after the taper" % (
                    name, fraction, metrics["skill"],
                    metrics["samples"], 100 * multiplier))
    return ("%s sizes at the %.2fx floor because its graded chances "
            "have not beaten the market price yet (skill %+.3f over "
            "%d chances), at %.0f%% of full size after the taper" % (
                name, fraction, metrics["skill"], metrics["samples"],
                100 * multiplier))


def evaluate(farm, lane, now=None):
    """Judge one lane once: recompute its metrics, fraction and
    protections from the record (under the lane's learned
    governing values), save them to the cache table, and return
    the full answer, including one plain-English sentence for
    screens."""
    now = time.time() if now is None else float(now)
    ensure_schema(farm)
    params = params_for(farm, lane, create=False)
    verdict = protection(farm, lane, now)
    metrics = verdict["metrics"]
    if verdict.get("skipped"):
        # Transition-guarded alert, read against the state row
        # this evaluation is about to overwrite.
        _note_allowance_missing(farm, lane, now)
    fraction = _fraction_for(metrics["skill"], verdict["blocked"],
                             params)
    out = {
        "lane": str(lane or ""), "fraction": fraction,
        "multiplier": verdict["multiplier"],
        "blocked": verdict["blocked"], "reason": verdict["reason"],
        "cooldown_until": verdict["cooldown_until"],
        "skill": metrics["skill"], "samples": metrics["samples"],
        "drawdown": metrics["drawdown"],
        "consecutive_losses": metrics["consecutive_losses"],
        "net_pnl": metrics["net_pnl"],
        "params": {k: params[k] for k in PRIORS},
    }
    out["plain"] = _plain(out["lane"], fraction, out["multiplier"],
                          out["blocked"], out["reason"], metrics)
    # The state cache joins the caller's transaction when one is
    # open (a pick batch is one commit -- a governor verdict must
    # never split it); standalone, it commits on its own. farm.ex
    # always commits, so this write goes through the connection.
    with farm.lock:
        was = farm.db.in_transaction
        farm.db.execute(
            "INSERT INTO governor_state(lane,updated_ts,fraction,"
            "multiplier,blocked,reason,skill,samples,drawdown) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(lane) DO UPDATE "
            "SET updated_ts=excluded.updated_ts, "
            "fraction=excluded.fraction, "
            "multiplier=excluded.multiplier, "
            "blocked=excluded.blocked, reason=excluded.reason, "
            "skill=excluded.skill, samples=excluded.samples, "
            "drawdown=excluded.drawdown",
            (out["lane"], now, fraction, out["multiplier"],
             1 if out["blocked"] else 0, out["reason"], out["skill"],
             out["samples"], out["drawdown"]))
        if not was:
            farm.db.commit()
    return out


def evaluate_all(farm, now=None):
    """Judge every lane once, each on its own record: the
    short-window lane, the longer-markets lane and coins."""
    now = time.time() if now is None else float(now)
    return [evaluate(farm, lane, now) for lane in LANES]


# ------------------------------------------------------------------
# The governor analyst: one per lane, analyzes only. It computes
# each governing value from the lane's own record and SETS it --
# no step toward the answer, no range it must stay inside. A
# value moves only when the record indicates a different best;
# where the record is silent, the prior stands.
# ------------------------------------------------------------------

def _growth_optimal_multiplier(returns):
    """The fixed fraction of a bankroll that would have grown
    fastest on a stream of per-dollar returns: the m in [0, 1]
    maximizing sum(log(1 + m*r)). The domain is arithmetic -- a
    fraction of a bankroll lives in [0, 1], and any m that a
    single return would have ruined (1 + m*r <= 0) is infeasible
    by construction. The objective is concave in m, so a golden
    search finds the peak; the search resolution is numerics,
    not a governing number. Returns (best_m, objective_at_best).
    An empty or all-zero stream indicates nothing: (None, 0.0)."""
    rs = [float(r) for r in returns if r is not None
          and math.isfinite(float(r))]
    if not rs or all(r == 0.0 for r in rs):
        return None, 0.0
    hi = 1.0
    for r in rs:
        if r < 0:
            hi = min(hi, -1.0 / r)
    if hi <= 0:
        return 0.0, float("-inf")

    def obj(m):
        total = 0.0
        for r in rs:
            if 1.0 + m * r <= 0:
                return float("-inf")
            total += math.log(1.0 + m * r)
        return total

    lo = 0.0
    gr = (math.sqrt(5.0) - 1.0) / 2.0
    a, b = lo, hi * (1.0 - 1e-12)
    c = b - gr * (b - a)
    d = a + gr * (b - a)
    for _ in range(200):
        if b - a < 1e-9:
            break
        if obj(c) < obj(d):
            a = c
        else:
            b = d
        c = b - gr * (b - a)
        d = a + gr * (b - a)
    best = (a + b) / 2.0
    return best, obj(best)


def _episodes(rows, allowance):
    """The lane's drawdown episodes from its finished record,
    oldest first: (depth_share, recovered) per episode, where
    depth is the fall from the running peak to the episode's
    lowest point as a share of the allowance, and recovered is
    True when the record later climbed back to that peak."""
    out = []
    total = 0.0
    peak = 0.0
    depth = 0.0
    for row in rows:
        total += float(row["pnl"])
        if total >= peak:
            if depth > 0:
                out.append((depth, True))
                depth = 0.0
            peak = total
        else:
            depth = max(depth, (peak - total) / allowance)
    if depth > 0:
        out.append((depth, False))
    return out


def _best_run_skill(farm, lane, now):
    """The skill the lane itself posted over its best run in the
    record: the stretch since the cumulative edge over the market
    price last bottomed out, when it has climbed since. This is
    the full-skill mark's evidence -- the level the lane's own
    record shows it can reach -- not a hand-set +0.10."""
    sample_lane, _pick_lanes = _lane_keys(lane)
    try:
        from .learning import calibration_samples
        samples = calibration_samples(farm, now)
    except Exception:
        samples = []
    usable = [s for s in samples or []
              if s.get("lane") == sample_lane
              and s.get("prob_up") is not None
              and _num(s.get("prob_up")) is not None
              and _num(s.get("ts")) is not None
              and float(s["ts"]) < now]
    model = sorted((s for s in usable if s.get("source") == "model"),
                   key=lambda s: float(s["ts"]))
    market = sorted((s for s in usable if s.get("source") == "market"),
                    key=lambda s: float(s["ts"]))
    if not model or not market:
        return None
    events = []
    for s in model:
        events.append((float(s["ts"]), 0,
                       -((float(s["prob_up"]) - int(s["won_up"])) ** 2)))
    for s in market:
        events.append((float(s["ts"]), 1,
                       (float(s["prob_up"]) - int(s["won_up"])) ** 2))
    events.sort(key=lambda e: (e[0], e[1]))
    total = 0.0
    trough = 0.0
    trough_ts = None
    i = 0
    while i < len(events):
        ts = events[i][0]
        while i < len(events) and events[i][0] == ts:
            total += events[i][2]
            i += 1
        if total < trough:
            trough = total
            trough_ts = ts
    if trough_ts is None or total <= trough:
        return None
    strong_model = [s for s in model if float(s["ts"]) > trough_ts]
    if not strong_model:
        return None
    start = min(float(s["ts"]) for s in strong_model)
    strong_market = [s for s in market if float(s["ts"]) >= start]
    brier_model = _brier(strong_model)
    brier_market = _brier(strong_market)
    if not brier_market:
        return None
    return round((brier_market - brier_model) / brier_market, 6)


class GovernorAnalyst:
    """One lane's governor analyst. ANALYZES ONLY: it reads the
    lane's finished picks and graded chances, computes what each
    governing value should be from that record, and sets it,
    recording every change in the shared allocation_adjustments
    record with before/after values and the evidence. It never
    picks, never sizes a live pick, and never touches another
    lane's values."""

    def __init__(self, farm, lane):
        if lane not in LANES:
            raise ValueError("unknown lane %r" % lane)
        self.farm = farm
        self.lane = lane
        ensure_schema(farm)
        from . import allocation
        allocation.ensure_schema(farm)   # the adjustments record
        # is shared with the allocation and edge analysts

    def _adjust(self, param, before, after, evidence, reason, now):
        farm = self.farm
        farm.ex("INSERT INTO allocation_adjustments(ts, platform,"
                " param, before_value, after_value, evidence, "
                "reason) VALUES(?,?,?,?,?,?,?)",
                (now, self.lane, "governor_" + param, before, after,
                 json.dumps(evidence, default=str), reason))
        farm.ex("UPDATE governor_params SET value=?, "
                "updated_ts=?, version=COALESCE(version,1)+1 "
                "WHERE lane=? AND param=?",
                (after, now, self.lane, param))
        return {"param": param, "before": before, "after": after,
                "reason": reason}

    def _set(self, params, param, indicated, evidence, reason, now,
             adjustments):
        """Set one governing value to the record-indicated best.
        No move when the record indicates nothing (None), and no
        move when the current value already is the indicated one
        -- the analyst changes a number only when the lane's own
        record says a different number is better."""
        if indicated is None:
            return
        if param in INT_PARAMS:
            indicated = int(round(float(indicated)))
        else:
            indicated = round(float(indicated), 6)
        before = params[param]
        if param in INT_PARAMS:
            before = int(round(float(before)))
        if indicated == before:
            return
        adjustments.append(self._adjust(param, before, indicated,
                                        evidence, reason, now))
        params[param] = indicated

    def review(self, now=None):
        now = time.time() if now is None else float(now)
        farm = self.farm
        lane = self.lane
        params = params_for(farm, lane, create=True)
        rows = _finished_picks(farm, lane)
        allowance = _allowance(farm)
        metrics = lane_metrics(farm, lane, now)
        if allowance is None:
            # No recorded whole (see _allowance): the review
            # SKIPS -- the skip is written to the reviews record
            # and evaluate() records the verdict + the
            # records_failure alert. Nothing is judged against
            # an invented number.
            plain = ("%s governor review skipped: the account's "
                     "allowance is not recorded and the money "
                     "ledger states no whole, so no governing "
                     "value was judged against an invented "
                     "number." % lane.capitalize())
            farm.ex("INSERT INTO governor_reviews(ts, lane, plain, "
                    "evidence) VALUES(?,?,?,?)",
                    (now, lane, plain, json.dumps(
                        {"lane": lane,
                         "skipped": "allowance_missing"},
                        default=str)))
            evaluate(farm, lane, now)
            return {"lane": lane, "skipped": plain,
                    "adjustments": []}
        adjustments = []
        evidence = {"lane": lane,
                    "finished_picks": len(rows),
                    "net_pnl": metrics["net_pnl"],
                    "skill": metrics["skill"],
                    "samples": metrics["samples"],
                    "drawdown": metrics["drawdown"],
                    "params_before": {k: params[k] for k in PRIORS}}

        # -- The fraction curve, from the finished record's own
        # per-dollar returns. The ceiling is the growth-optimal
        # fraction over the whole record; the floor is the same
        # computation over just the picks the lane made while it
        # was below its peak (its weak stretches). A lane whose
        # weak stretches lost money at every fraction gets a
        # floor of 0 from its own record -- the data's answer,
        # not a cap.
        returns = []
        weak_returns = []
        total = 0.0
        peak = 0.0
        for row in rows:
            cost = _pick_cost(row)
            pnl = float(row["pnl"])
            if cost > 0:
                r = pnl / cost
                returns.append(r)
                if total < peak:
                    weak_returns.append(r)
            total += pnl
            peak = max(peak, total)
        best_max, obj_max = _growth_optimal_multiplier(returns)
        if best_max is not None:
            cur_obj = None
            cur = float(params["fraction_max"])
            try:
                cur_obj = sum(math.log(1.0 + cur * r) for r in returns
                              if 1.0 + cur * r > 0)
                if any(1.0 + cur * r <= 0 for r in returns):
                    cur_obj = float("-inf")
            except (ValueError, OverflowError):
                cur_obj = float("-inf")
            if cur_obj is None or obj_max > cur_obj + 1e-12:
                ev = dict(evidence,
                          growth_optimal_fraction=best_max,
                          record_growth_at_best=round(obj_max, 6),
                          record_growth_at_current=(
                              None if cur_obj in (None, float("-inf"))
                              else round(cur_obj, 6)))
                self._set(
                    params, "fraction_max", best_max, ev,
                    "%s governor review: the growth-optimal Kelly "
                    "fraction over its own %d finished picks is "
                    "%.3fx (their returns per dollar compound "
                    "fastest there), so the fraction ceiling moves "
                    "%.3f -> %.3f." % (
                        lane.capitalize(), len(returns), best_max,
                        float(params["fraction_max"]), best_max),
                    now, adjustments)
        best_floor, _obj = _growth_optimal_multiplier(weak_returns)
        if best_floor is not None:
            ev = dict(evidence,
                      weak_stretch_picks=len(weak_returns),
                      growth_optimal_weak_fraction=best_floor)
            self._set(
                params, "fraction_floor", best_floor, ev,
                "%s governor review: over the %d picks it made "
                "while below its peak, the growth-optimal fraction "
                "is %.3fx, so the fraction floor moves %.3f -> "
                "%.3f." % (lane.capitalize(), len(weak_returns),
                           best_floor,
                           float(params["fraction_floor"]),
                           best_floor), now, adjustments)

        # -- The full-skill mark: the skill the lane itself
        # posted over its best run in the record.
        strong_skill = _best_run_skill(farm, lane, now)
        if strong_skill is not None and strong_skill > 0:
            ev = dict(evidence, best_run_skill=strong_skill)
            self._set(
                params, "skill_full", strong_skill, ev,
                "%s governor review: over its best run in the "
                "record its graded chances scored skill %+.3f "
                "against the market price, so that -- not a fixed "
                "+0.10 -- is the skill that earns its full "
                "fraction." % (lane.capitalize(), strong_skill),
                now, adjustments)

        # -- The taper and the lockout's drawdown bar share one
        # piece of evidence: the deepest fall the lane has
        # itself recovered from (its demonstrated recovery
        # depth). Deeper than that is, by its own record, new
        # territory.
        episodes = _episodes(rows, allowance)
        recovered = [d for d, ok in episodes if ok]
        if recovered:
            scale = max(recovered)
            scale_note = ("the deepest drawdown it has itself "
                          "recovered from is %.1f%% of the "
                          "allowance" % (100 * scale))
        elif episodes:
            scale = max(d for d, _ok in episodes)
            scale_note = ("it has never yet recovered from a "
                          "drawdown; the deepest fall in its "
                          "record is %.1f%% of the allowance"
                          % (100 * scale))
        else:
            scale = None
            scale_note = "no drawdown in its record yet"
        if scale is not None and scale > 0:
            ev = dict(evidence, drawdown_episodes=[
                [round(d, 6), ok] for d, ok in episodes],
                recovery_scale=round(scale, 6))
            self._set(
                params, "taper_full", scale, ev,
                "%s governor review: %s, so the taper now "
                "bottoms out at that depth instead of a fixed "
                "10%%." % (lane.capitalize(), scale_note),
                now, adjustments)
            self._set(
                params, "lockout_drawdown", scale, ev,
                "%s governor review: %s, so a drawdown past that "
                "depth is the real thing by its own record; the "
                "lockout's drawdown bar moves to %.1f%%." % (
                    lane.capitalize(), scale_note, 100 * scale),
                now, adjustments)

        # -- The taper floor: replay the lane's own equity curve
        # under every candidate floor and keep the one that
        # would have left the lane with the most money. The
        # replay treats each recorded result as the size the
        # pick would have had at a multiplier of 1 (the recorded
        # results already carry the old taper inside them; the
        # replay is the record's own model of itself, stated as
        # such in the evidence).
        if episodes:
            taper_full_now = float(params["taper_full"])

            def _replay(floor):
                p = 0.0
                pk = 0.0
                for row in rows:
                    dd = (pk - p) / allowance
                    if dd <= 0.0 or taper_full_now <= 0:
                        mult = 1.0
                    elif dd >= taper_full_now:
                        mult = floor
                    else:
                        mult = 1.0 - (1.0 - floor) * dd / taper_full_now
                    p += float(row["pnl"]) * mult
                    pk = max(pk, p)
                return p

            candidates = [i / 100.0 for i in range(101)]
            scored = [(cand, _replay(cand)) for cand in candidates]
            best_pnl = max(v for _c, v in scored)
            best_floors = [c for c, v in scored
                           if v >= best_pnl - 1e-9]
            cur_floor = float(params["taper_floor"])
            if not any(abs(c - cur_floor) < 1e-9
                       for c in best_floors):
                chosen = min(best_floors,
                             key=lambda c: abs(c - cur_floor))
                ev = dict(evidence,
                          replay_best_floor=chosen,
                          replay_pnl_at_best=round(best_pnl, 4),
                          replay_pnl_at_current=round(
                              _replay(cur_floor), 4))
                self._set(
                    params, "taper_floor", chosen, ev,
                    "%s governor review: replaying its own "
                    "finished record under every taper floor, "
                    "%.2f leaves it with the most money ($%+.2f "
                    "against $%+.2f at the current floor), so "
                    "the deepest taper multiplier moves %.2f -> "
                    "%.2f." % (lane.capitalize(), chosen, best_pnl,
                               _replay(cur_floor), cur_floor,
                               chosen), now, adjustments)

        # -- The cooldown: the streak length after which the
        # lane's own next picks lost money on average, and the
        # rest its own record shows it needed -- the time from a
        # bad streak's last loss to its next win.
        seq = [(float(r["pnl"]), _pick_ts(r)) for r in rows]
        streak_before = []
        run = 0
        for pnl, _ts in seq:
            streak_before.append(run)
            run = run + 1 if pnl < 0 else 0
        new_losses = None
        for L in range(1, (max(streak_before) if streak_before
                           else 0) + 1):
            follow = [seq[j][0] for j in range(len(seq))
                      if streak_before[j] >= L]
            if follow and sum(follow) / len(follow) < 0:
                new_losses = L
                break
        if new_losses is not None:
            ev = dict(evidence, streak_aftermath={
                "losses": new_losses,
                "follow_picks": len([1 for j in range(len(seq))
                                     if streak_before[j]
                                     >= new_losses])})
            self._set(
                params, "cooldown_losses", new_losses, ev,
                "%s governor review: in its own record, picks "
                "made after %d straight losses lost money on "
                "average, and no shorter streak shows that -- "
                "so %d is where its cooldown starts." % (
                    lane.capitalize(), new_losses, new_losses),
                now, adjustments)
        need = int(params["cooldown_losses"])
        if need >= 1:
            waits = []
            i = 0
            while i < len(seq):
                if seq[i][0] < 0:
                    j = i
                    while j + 1 < len(seq) and seq[j + 1][0] < 0:
                        j += 1
                    if j - i + 1 >= need:
                        for k in range(j + 1, len(seq)):
                            if seq[k][0] > 0:
                                waits.append(seq[k][1] - seq[j][1])
                                break
                    i = j + 1
                else:
                    i += 1
            if waits:
                rest = float(statistics.median(waits))
                ev = dict(evidence, past_rests_seconds=[
                    round(w, 1) for w in waits],
                    median_rest_seconds=round(rest, 1))
                self._set(
                    params, "cooldown_seconds", rest, ev,
                    "%s governor review: after its past streaks "
                    "of %d+ losses, its next win came a median "
                    "%d seconds later in its own record, so that "
                    "is its cooldown length." % (
                        lane.capitalize(), need, int(rest)),
                    now, adjustments)

        # -- The lockout's skill bar: the noise in the lane's
        # own skill estimate. Worse than the price by more than
        # this is a verdict; inside it is weather.
        noise = _skill_noise(farm, lane, now)
        if noise is not None:
            ev = dict(evidence, skill_noise=round(noise, 6),
                      skill=metrics["skill"],
                      samples=metrics["samples"])
            self._set(
                params, "lockout_skill", -noise, ev,
                "%s governor review: the standard error of its "
                "skill estimate over its current run (%d graded "
                "chances) is %.3f, so the lockout bar sits at "
                "%+.3f -- worse than the market price by more "
                "than its own record's noise." % (
                    lane.capitalize(), metrics["samples"], noise,
                    -noise), now, adjustments)

        plain = ("%s governor review: %d finished picks (net "
                 "$%+.2f), skill %s over %d chances, drawdown "
                 "%.1f%%; %s." % (
                     lane.capitalize(), len(rows),
                     metrics["net_pnl"],
                     ("%+.3f" % metrics["skill"])
                     if metrics["skill"] is not None else "unjudged",
                     metrics["samples"], 100 * metrics["drawdown"],
                     ("adjustments: " + "; ".join(
                         "%s %.4g -> %.4g" % (
                             a["param"], a["before"], a["after"])
                         for a in adjustments))
                     if adjustments else
                     "no governing value moved (the record "
                     "indicates nothing better than the values in "
                     "force)"))
        farm.ex("INSERT INTO governor_reviews(ts, lane, plain, "
                "evidence) VALUES(?,?,?,?)",
                (now, lane, plain,
                 json.dumps(evidence, default=str)))
        # Refresh the verdict cache under the new values.
        evaluate(farm, lane, now)
        return {"lane": lane, "adjustments": adjustments,
                "plain": plain,
                "params": params_for(farm, lane, create=False)}


def review_all(farm, now=None, force=False):
    """Every lane's governor analyst reviews its own record.
    Run by the history/records crew beside the allocation and
    edge analysts when new graded evidence lands (force=True
    on the evidence event); REVIEW_THROTTLE is the backstop
    cadence only. The analysts write governing values and
    records, never picks."""
    now = time.time() if now is None else float(now)
    ensure_schema(farm)
    try:
        last = float(farm.get_setting("governor_last_review", "")
                     or 0)
    except Exception:
        last = 0.0
    if not force and now - last < REVIEW_THROTTLE:
        return {"skipped": "the governor analysts reviewed "
                           "%.0fs ago" % (now - last)}
    farm.set_setting("governor_last_review", str(now))
    out = {"ran": True, "ts": now, "lanes": {}}
    for lane in LANES:
        try:
            out["lanes"][lane] = GovernorAnalyst(farm, lane).review(now)
        except Exception as e:
            out["lanes"][lane] = {"error": "%s: %s"
                                  % (type(e).__name__, e)}
    return out


def analyst_status(farm, now=None):
    """Plain per-lane lines for screens: the governing values in
    force and the newest change's reason, if any."""
    lines = []
    for lane in LANES:
        params = params_for(farm, lane, create=False)
        line = ("%s governor: Kelly %.3fx-%.3fx (full at skill "
                "%+.3f), taper bottoms at %.0f%% of its peak "
                "drawdown, cooldown %d losses / %d seconds, "
                "lockout below skill %+.3f with drawdown past "
                "%.1f%%." % (
                    lane.capitalize(), float(params["fraction_floor"]),
                    float(params["fraction_max"]),
                    float(params["skill_full"]),
                    100 * float(params["taper_floor"]),
                    int(params["cooldown_losses"]),
                    int(params["cooldown_seconds"]),
                    float(params["lockout_skill"]),
                    100 * float(params["lockout_drawdown"])))
        if _exists(farm, "allocation_adjustments"):
            adj = farm.one(
                "SELECT * FROM allocation_adjustments WHERE "
                "platform=? AND param LIKE 'governor_%' "
                "ORDER BY ts DESC, id DESC LIMIT 1", (lane,))
            if adj:
                line += " Last learned change: %s" % adj["reason"]
        lines.append(line)
    return lines
