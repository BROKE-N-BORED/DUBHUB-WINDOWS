"""A sizing governor for each lane: pauses and tapers, never a
fixed daily-loss stop.

What this is, in plain words: before a lane's picks are sized,
this module looks at that lane's own graded record and answers
three questions -- how good are its graded chances compared with
the market's own price, how far has it fallen from its best
point, and has it just lost several in a row.  The answers set
one fraction (how much of the allowance a full-strength pick may
use), one taper multiplier (how much that fraction shrinks while
the lane is in a drawdown), and, in two narrow cases, a pause.

The pattern is the protections idea -- rest a lane that is
hurting, shrink it while it recovers, let it earn size back --
with no calendar in it at all:

* There is NO daily-loss stop anywhere in this module and no
  calendar-day logic of any kind.  A lane that lost heavily
  today but is barely below its peak, with graded chances still
  beating the market price, is not paused.  Only the three
  protections below can pause or shrink a lane, and each one
  lifts by itself when the record it reads has changed.
* A short cooldown after three straight losses, measured from
  the third loss itself, not from midnight.
* A drawdown taper: the deeper the fall from the lane's peak
  (as a share of the whole allowance), the smaller the size,
  shrinking smoothly with no cliff edge.
* A lockout only when two things are true together: the lane's
  graded chances are running worse than the market's own price
  over a large sample, AND the drawdown is real.  Either one
  alone pauses nothing.

Everything here is derived, never latched.  ``governor_state``
is only a cache of the last answer, rewritten on each
evaluation; the truth is always recomputed from the finished
picks and the graded chances, so a protection lifts the moment
the record says it should, with nothing to clear by hand.

Sizing rules this module carries (the approved research sizing
rules): fractional Kelly between 0.10x and 0.25x, a 5 percent
per-trade cap, and a 10 percent event-group worst-case cap, the
caps as fractions of the allowance.  The Kelly fraction from
here is the ONLY Kelly fraction source once the pick chain is
wired to it, and fractions feed calibrated chances only -- the
caller must pass the calibrated chance, never the raw model
chance; this module cannot see the pick, so it documents the
rule instead of enforcing it.

Paper only, like the rest of the farm.  No network, no orders:
this module reads the farm's own tables and writes its cache.
"""
import math
import time

# The lanes the governor judges, each on its own record only.
LANES = ("kalshi", "polymarket", "coins")

# Approved research sizing rules, as fractions of the allowance:
# fractional Kelly 0.10-0.25x (see kelly_fraction), a 5% per-trade
# cap, and a 10% event-group worst-case cap (all the picks that
# share one event together may not put more than this at risk).
PER_TRADE_CAP = 0.05
EVENT_GROUP_CAP = 0.10

FRACTION_FLOOR = 0.10     # fractional Kelly floor, x
FRACTION_MAX = 0.25       # fractional Kelly ceiling, x
SKILL_FULL = 0.10         # skill at or above this earns the max
MIN_MODEL_SAMPLES = 50    # under this, skill is not judged at all
MAX_MODEL_SAMPLES = 300   # the most recent graded chances that count
LOCKOUT_SKILL = -0.02     # graded chances this far under the market...
LOCKOUT_SAMPLES = 200     # ...over at least this many chances...
LOCKOUT_DRAWDOWN = 0.05   # ...and a drawdown past this, together, lock
COOLDOWN_LOSSES = 3       # straight losses that start a cooldown
COOLDOWN_SECONDS = 1800   # the cooldown: 30 minutes from the 3rd loss
TAPER_START = 0.0         # taper starts with the first dollar of
# drawdown: any loss below the lane's peak shrinks the next size
# a little, so a loss visibly changes the next pick at once
TAPER_FULL = 0.10         # drawdown at the deepest taper
TAPER_FLOOR = 0.4         # the deepest taper multiplier
DEFAULT_ALLOWANCE = 1000.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS governor_state(
 lane TEXT PRIMARY KEY, updated_ts REAL, fraction REAL,
 multiplier REAL, blocked INTEGER, reason TEXT, skill REAL,
 samples INTEGER, drawdown REAL);
"""


def ensure_schema(farm):
    """Create the cache table if it is missing.  Safe to call on
    every evaluation: the table is a derived cache, so losing it
    would lose nothing -- the next evaluation rewrites it."""
    with farm.lock:
        was = farm.db.in_transaction
        farm.db.execute(SCHEMA)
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
    """The one fake allowance, from the settings table.  An
    untyped or unreadable allowance falls back to 1000, the same
    fallback the pick chain's own test numbers use, so a drawdown
    share is always against a stated whole."""
    value = None
    try:
        value = _num(farm.get_setting("dyn_allowance", ""))
    except Exception:
        value = None
    return value if value and value > 0 else DEFAULT_ALLOWANCE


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


def _brier(samples):
    """Mean squared miss of a set of graded chances, in the Up
    view: (chance said - what happened) squared, averaged.  Lower
    is better; a coin-flip chance on every outcome scores 0.25."""
    if not samples:
        return None
    return sum((float(s["prob_up"]) - int(s["won_up"])) ** 2
               for s in samples) / len(samples)


def _skill(farm, lane, now):
    """(skill, model samples used) for one lane, strictly before
    ``now``.

    Skill is how much better the model's graded chances scored
    than the market's own prices on the same kind of record:
    (market miss - model miss) / market miss, so +0.10 means the
    model's chances missed 10 percent less than the price did,
    and a negative number means the price was the better judge.
    The model side is its most recent 300 graded chances; the
    market side is the market prices inside that same stretch of
    time, so the two are compared over one window, never over
    different eras.  Under 50 model chances there is no verdict
    at all -- skill is None, which never locks a lane out and
    never raises its fraction above the floor."""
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
                   key=lambda s: float(s["ts"]),
                   reverse=True)[:MAX_MODEL_SAMPLES]
    if len(model) < MIN_MODEL_SAMPLES:
        return None, len(model), None, None
    start = min(float(s["ts"]) for s in model)
    market = [s for s in usable if s.get("source") == "market"
              and float(s["ts"]) >= start]
    brier_model = _brier(model)
    brier_market = _brier(market)
    if not brier_market:
        return None, len(model), brier_model, brier_market
    skill = (brier_market - brier_model) / brier_market
    return round(skill, 6), len(model), brier_model, brier_market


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
    third_loss_ts = None
    for row in newest_first:
        if float(row["pnl"]) < 0:
            streak += 1
            if streak == COOLDOWN_LOSSES:
                third_loss_ts = _pick_ts(row)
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
        "drawdown": round(drawdown_dollars / allowance, 6),
        "drawdown_dollars": round(drawdown_dollars, 6),
        "consecutive_losses": streak,
        "third_loss_ts": third_loss_ts,
        "n_finished": len(rows),
        "net_pnl": round(total, 6),
    }


def _fraction_for(skill, blocked):
    """The fractional Kelly fraction for a skill verdict: the
    0.10 floor, rising smoothly to the 0.25 ceiling as skill
    reaches +0.10, and 0 while a protection has the lane paused.
    A lane with no verdict yet, or a verdict at or below the
    market's own price, sits at the floor -- small, never zero,
    until a protection (not a weak record alone) pauses it."""
    if blocked:
        return 0.0
    if skill is not None and skill > 0:
        return round(FRACTION_FLOOR + (FRACTION_MAX - FRACTION_FLOOR)
                     * min(1.0, skill / SKILL_FULL), 6)
    return FRACTION_FLOOR


def kelly_fraction(farm, lane, now=None):
    """This lane's Kelly fraction right now: 0.10 at the floor,
    up to 0.25 when its graded chances beat the market price by
    enough, and 0.0 while a protection has it paused.

    This is the ONLY Kelly fraction source once the pick chain is
    wired to the governor.  The fraction feeds calibrated chances
    only -- the caller sizes from the calibrated chance, never
    the raw model chance; the governor reads the graded record,
    not the pick in hand, so that rule is the caller's to keep
    and is stated here so nobody wires it to the raw number."""
    now = time.time() if now is None else float(now)
    verdict = protection(farm, lane, now)
    metrics = lane_metrics(farm, lane, now)
    return _fraction_for(metrics["skill"], verdict["blocked"])


def protection(farm, lane, now=None):
    """The protections for one lane: a taper multiplier, and a
    pause only for the cooldown or the lockout described in the
    module docstring.  Returns multiplier, blocked, reason and
    cooldown_until (None when no cooldown is running).

    Nothing here reads a calendar: there is no daily-loss stop,
    no today, no midnight.  A cooldown is measured from the third
    straight loss itself and ends 30 minutes after it; a lockout
    lasts exactly as long as the graded record and the drawdown
    both still say it should."""
    now = time.time() if now is None else float(now)
    metrics = lane_metrics(farm, lane, now)
    drawdown = metrics["drawdown"]
    if drawdown <= TAPER_START:
        multiplier = 1.0
    elif drawdown >= TAPER_FULL:
        multiplier = TAPER_FLOOR
    else:
        multiplier = round(
            1.0 - (1.0 - TAPER_FLOOR)
            * (drawdown - TAPER_START) / (TAPER_FULL - TAPER_START), 6)
    blocked = False
    reasons = []
    cooldown_until = None
    if metrics["consecutive_losses"] >= COOLDOWN_LOSSES \
            and metrics["third_loss_ts"]:
        cooldown_until = metrics["third_loss_ts"] + COOLDOWN_SECONDS
        if now < cooldown_until:
            blocked = True
            reasons.append(
                "Cooldown: %d straight losses, so this lane rests "
                "until %s (30 minutes after the third loss); it "
                "resumes by itself then, no daily-loss stop is "
                "involved" % (
                    metrics["consecutive_losses"],
                    time.strftime("%I:%M %p", time.localtime(cooldown_until))))
        else:
            cooldown_until = None
    skill = metrics["skill"]
    if skill is not None and skill <= LOCKOUT_SKILL \
            and metrics["samples"] >= LOCKOUT_SAMPLES \
            and drawdown > LOCKOUT_DRAWDOWN:
        blocked = True
        reasons.append(
            "Locked out: this lane's graded chances are running "
            "worse than the market price (skill %+.3f over %d "
            "graded chances) and the drawdown is real (%.1f%% of "
            "the allowance below its peak); it lifts by itself "
            "when the graded record improves" % (
                skill, metrics["samples"], 100 * drawdown))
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
    protections from the record, save them to the cache table,
    and return the full answer, including one plain-English
    sentence for screens."""
    now = time.time() if now is None else float(now)
    ensure_schema(farm)
    verdict = protection(farm, lane, now)
    metrics = verdict["metrics"]
    fraction = _fraction_for(metrics["skill"], verdict["blocked"])
    out = {
        "lane": str(lane or ""), "fraction": fraction,
        "multiplier": verdict["multiplier"],
        "blocked": verdict["blocked"], "reason": verdict["reason"],
        "cooldown_until": verdict["cooldown_until"],
        "skill": metrics["skill"], "samples": metrics["samples"],
        "drawdown": metrics["drawdown"],
        "consecutive_losses": metrics["consecutive_losses"],
        "net_pnl": metrics["net_pnl"],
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
