"""The edge analyst: the worker that owns every edge-related demand
value and SETS each one to whatever the graded record says is best.

One coordinator, one analyst per platform (the same worker shape
the allocation analyst uses, over the same allocation_adjustments
ledger). The owned values are the numbers that used to sit as
frozen constants inside the pickers and coin gates: the Kalshi
setup's edge bar and entry window, the registered Kalshi lanes'
bar, Polymarket's edge bar / probability band / volatility stress /
liquidity gate / open-per-coin count, and the coin scan's volume,
spread, ATR and move-share demands. Before this worker existed
those numbers were somebody's guess typed into source; afterwards
each one is a decision this worker makes from the platform's own
graded record -- and re-makes as the record grows.

HOW A VALUE IS SET (Joshua's governor principle, 2026-12-19):
"every governing value is a worker's decision based on factual
analytical data -- set to whatever the data says is best, set
directly." The analyst computes, from the variant's FULL graded
record -- settled outcomes at the current bar plus shadow-graded
refusals, all after fees -- the demand value that record totals
best at, and SETS the value to it. The computation is the whole
mechanism:

  * No step cap: nothing limits how far a value may move in one
    review. (An earlier build of this module capped every move
    at a 10% relative step; Joshua overruled it by name -- "Who
    said anything about creating new bars at 10%?" -- and the
    step, and every constant like it, is gone.)
  * No ceiling, no learned range, no notch, no flat evidence
    count: the whole record is used however large or small it
    is, and the value lands exactly where the record totals
    best.
  * No separate easing guard and no margin: the graded record
    already contains the model's accuracy and the packet-fit
    evidence -- a guard constant would be another invented
    number standing between the evidence and the setting. If
    the record says a lower bar is best, the bar goes lower;
    if it says higher, it goes higher.

THE ONLY STANDING RULES, named here because they are not the
analyst's inventions:
  * Outcomes are after-fee values. That is already true in the
    record (settled pnl is net of fees; shadow grades subtract
    the fee at the graded price), so no fee term is added,
    floored or compared anywhere in this module.
  * Physical bounds of the domain: a probability stays inside
    0-1, a demanded percent inside 0-100, a demanded edge
    fraction inside 0-1, and counts/times never go negative. A
    count of open trades never goes to 0 -- closing a lane is
    the Emergency Stop's job, not a learned value.

HOW "BEST" IS COMPUTED, per shape of gate:
  * A minimum gate (an edge bar, a liquidity/volume floor, a
    volatility-survival bar, a move-share demand): every
    recorded judgement carries the gate value it was judged at
    and its graded outcome. For any candidate bar b, the
    record's total at b is the sum of the outcomes of the
    judgements b would have admitted. The best bar is the
    recorded value (or the current value) whose admitted total
    is highest; among values tied at the top, the one that
    admits the most recorded judgements (the record has no
    evidence against the extra ones), then the smallest value,
    so the answer is deterministic. Where the domain itself
    supplies a ceiling (an edge demand of 1.0 / 100%), the
    empty set -- admit nothing, total 0 -- is also a
    candidate: if everything the record graded lost money, the
    record's best answer is to demand the most the domain
    allows.
  * A maximum gate (a spread cap, the entry window): the
    mirror image -- totals over judgements at or under the
    cap; a cap of 0 admits nothing and is the domain's own
    floor for a spread.
  * A band (a probability band, an ATR band): the best band
    is the contiguous run of recorded judgements, in value
    order, whose outcomes total the most; the band's ends are
    that run's own recorded values.
  * A grouped value (the coin entry offset, the ATR stop):
    each distinct recorded value has its own realized total;
    the best is the value with the highest total.
  * The open-per-coin count: an exact two-value comparison --
    the recorded total under the current count against the
    same total plus the graded outcomes of the candidates the
    count itself turned away. If the turned-away candidates
    net positive, the record says one more slot is best.

POPULATIONS (which record grades which value):
  * Kalshi setup: dynamic_picks on the kalshi lanes -- settled
    picks per contract (pnl / filled), plus refused picks whose
    shadow grade exists AND whose recorded edge was below the
    bar recorded on the pick itself (the bar's own refusals;
    refusals for other reasons say nothing about this bar).
    The entry window grades from the same rows' recorded
    seconds_left.
  * Registered Kalshi lanes: learning_outcomes -- taken trades
    closed per contract, plus non-taken rows graded by the
    learning bench whose edge was at or under the bar recorded
    on the row.
  * Polymarket: polymarket_candidate_history -- every candidate
    the lane judged, taken or refused, graded by the market's
    recorded outcome (polymarket_shadow): would-be pnl per
    share after the taker fee at the recorded ask. The
    volatility survival value is recomputed per candidate from
    its recorded inputs (kind, spot, strike, daily volatility,
    days, ask, fee rate): the stress at which its robust edge
    reaches zero.
  * Coins: settled coin picks for the scan gates (volume,
    spread, ATR band, and the move-share break-even each
    pick's own horizon plan recorded); closed spot campaigns
    for the entry offset and the ATR stop, whose recorded
    parameters are the values that were actually run. Coin
    REFUSALS carry no shadow grade -- the coin grader states
    plainly that a refused coin pick cannot be honestly
    replayed -- so coin values are set from the settled record
    only, never from invented grades.

REGISTERED BUT NEVER MOVED BY THIS ANALYST (named, with
reasons):
  * Polymarket trade_liquidity: no live code reads it (the
    history writer stores it only); there is no gate for a
    record to grade.
  * Coins size_volume_share: a position-sizing input, not a
    gate; no graded population judges it. (A share is the
    allocation analyst's species, not this one's.)

DELIBERATELY NOT OWNED HERE, unchanged: learning_extra_edge
(the learning engine's own research parameter), the registered
lanes' dynamic_edge_bar key (written by nothing, read by
nothing), the learning bench's research band and window
(measurement instruments, not demands on live picks), every
honesty gate (maker-fill evidence, staleness, UNCLEAR regimes,
arbitrage fee-clearing), the governor's real-loss floor (a
safety floor, not a demand), the allocation analyst's
parameters and bounds, the DUST line, and the Emergency Stop
(Joshua's hand, not a number). Steering (dubhub43) is
untouched: it adjusts the judged chance; this analyst adjusts
the demand. Separate roles.

Every set is written to allocation_adjustments with the before
and after values and the evidence pack behind it, so any move
can be audited and reversed from the record. Values this
analyst has never set sit at their priors -- the values the
frozen constants held when this worker took over -- and a
platform with no graded record yet keeps its priors until the
record says otherwise.
"""

import json
import math

from .allocation import PLATFORMS, PLATFORM_LANES

SCHEMA = """
CREATE TABLE IF NOT EXISTS edge_params(
 platform TEXT NOT NULL, variant TEXT NOT NULL, param TEXT NOT NULL,
 value REAL, updated_ts REAL, version INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(platform, variant, param));
CREATE TABLE IF NOT EXISTS edge_reviews(
 id INTEGER PRIMARY KEY, ts REAL, platform TEXT, variant TEXT,
 summary TEXT);
"""

# BACKSTOP cadence only (events.py): the review's real trigger
# is new graded evidence landing, which runs it on the event
# with this throttle bypassed. This number only catches
# evidence that arrived without an event; it is not a bound on
# how far or whether a value may move.
REVIEW_THROTTLE = 600

# Priors: the values the gates were fixed at when this worker
# took ownership. A prior is a starting point the record has not
# yet overruled, never a bound: the analyst may set any owned
# value to any value its record indicates.
PRIORS = {
    ("kalshi", "registered"): {"edge_bar": 0.03},
    ("polymarket", "main"): {
        "edge_bar": 0.04, "prob_band_lo": 0.12, "prob_band_hi": 0.88,
        "vol_robust": 0.20, "scan_liquidity": 1000.0,
        "trade_liquidity": 10000.0, "max_open_per_coin": 1},
    ("coins", "spot"): {
        "scan_min_volume": 1000000.0, "scan_max_spread_pct": 0.5,
        "scan_atr_lo_pct": 0.03, "scan_atr_hi_pct": 3.0,
        "candidate_max_spread": 0.005, "size_volume_share": 0.001,
        "setup_move_share": 0.75, "entry_atr_offset": 0.5,
        "stop_atr": 1.5},
}

# Parameters whose values are whole numbers -- a type fact, not
# a bound.
INT_PARAMS = {"max_open_per_coin", "entry_minutes_left"}

# Physical bounds of each value's domain -- the ONLY bounds in
# this module. (low, high); None means the domain itself has no
# bound on that side. A probability is 0-1 because probabilities
# are; a share is 0-1 because shares are; a count of open trades
# stops at 1 because 0 would be a shutdown, and shutdowns belong
# to the Emergency Stop.
DOMAIN = {
    "edge_bar": (0.0, 1.0),
    "prob_band_lo": (0.0, 1.0),
    "prob_band_hi": (0.0, 1.0),
    "vol_robust": (0.0, 1.0),
    "scan_liquidity": (0.0, None),
    "trade_liquidity": (0.0, None),
    "max_open_per_coin": (1, None),
    "scan_min_volume": (0.0, None),
    "scan_max_spread_pct": (0.0, None),
    "scan_atr_lo_pct": (0.0, None),
    "scan_atr_hi_pct": (0.0, None),
    "candidate_max_spread": (0.0, None),
    "size_volume_share": (0.0, 1.0),
    "setup_move_share": (0.0, None),
    "entry_atr_offset": (0.0, None),
    "stop_atr": (0.0, None),
}

VARIANTS = {platform: sorted({v for (p, v) in PRIORS if p == platform})
            for platform in PLATFORMS}
VARIANTS["kalshi"] = ["registered", "setup"]

# SANE BOUNDS (v2.4.7, audit 2026-12-20 §2.1): hard limits a learned
# value may NEVER cross, however the graded record totals. The
# analyst above may still set any value INSIDE these bounds
# directly from its record -- the step-cap ban stands -- but on
# 2026-12-20 the live record had run several gates into a wall no
# real market can pass: the coin ATR band collapsed to a single
# point (lo = hi = 0.910642), the spread ceilings reached exactly
# 0.0, the coin volume floor reached $244,321,398 against a
# $1,000,000 prior, and Polymarket's liquidity floor reached
# $31,062.64 against a $1,000 prior with its probability band's
# high end cut to 0.304 against a 0.12-0.88 prior band. Each bound
# below is derived from that parameter's own prior, cited inline:
# floors may rise to at most 10x their prior, caps keep a floor
# above zero, a probability band's high end may never fall below
# the midpoint (a band that admits no above-even chance is a
# wall, not a band), and each band keeps a minimum width, held
# as a pair in params_for (BAND_MIN_WIDTH): the ATR band can
# never again be the single point it was on XP, and the
# probability band can never shrink under 0.05.
SANE_BOUNDS = {
    "edge_bar": (0.001, 0.25),          # priors 0.03 / 0.04
    "min_edge_pct": (0.1, 25.0),        # setup presets 1.5-8 (%)
    "prob_band_lo": (0.02, 0.85),       # prior 0.12
    "prob_band_hi": (0.50, 0.98),       # prior 0.88, floor = midpoint
    "vol_robust": (0.02, 0.80),         # prior 0.20
    "scan_liquidity": (100.0, 10000.0),     # prior $1,000, cap 10x
    "scan_min_volume": (100000.0, 10000000.0),  # prior $1M, cap 10x
    "scan_max_spread_pct": (0.05, 2.0),     # prior 0.5%, floor > 0
    "candidate_max_spread": (0.0005, 0.02),  # prior 0.005, floor > 0
    "scan_atr_lo_pct": (0.01, 2.5),     # prior 0.03
    "scan_atr_hi_pct": (0.05, 5.0),     # prior 3.0
    "max_open_per_coin": (1, 5),        # prior 1
}

# Minimum width of a learned band, enforced on the pair: (low
# param, high param) -> (minimum width, absolute ceiling of the
# high end). A band narrower than this is widened at the high
# end first, then at the low end if the ceiling is reached.
BAND_MIN_WIDTH = {
    ("scan_atr_lo_pct", "scan_atr_hi_pct"): (0.25, 5.0),
    ("prob_band_lo", "prob_band_hi"): (0.05, 0.98),
}


def sane_clamp(param, value):
    """One value held inside its SANE_BOUNDS (and, for a parameter
    with no sane entry, returned unchanged). None stays None."""
    if value is None:
        return None
    bounds = SANE_BOUNDS.get(param)
    if bounds is None:
        return value
    return _clamp(float(value), bounds[0], bounds[1])


def _num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _clamp(value, lo, hi):
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def ensure_schema(farm):
    if getattr(farm, "_edge_schema_done", False):
        return
    from . import allocation
    allocation.ensure_schema(farm)   # the adjustments record is
    # shared: edge adjustments land in allocation_adjustments
    farm.db.executescript(SCHEMA)
    farm._edge_schema_done = True


def params_for(farm, platform, variant, create=True):
    """The variant's learned parameters, seeded from the PRIORS on
    first sight. With create=False this is strictly read-only --
    priors, version 0, no writes -- so a reader inside a pick batch
    can never write to the database."""
    priors = PRIORS.get((platform, variant), {})
    if not priors:
        return {}
    try:
        rows = farm.q("SELECT param,value FROM edge_params WHERE "
                      "platform=? AND variant=?", (platform, variant))
    except Exception:
        rows = []
    stored = {r["param"]: _num(r["value"]) for r in rows}
    if create and len(stored) < len(priors):
        for param, prior in priors.items():
            if param not in stored:
                farm.ex(
                    "INSERT OR IGNORE INTO edge_params(platform,"
                    "variant,param,value,updated_ts,version) "
                    "VALUES(?,?,?,?,?,1)",
                    (platform, variant, param, prior, 0.0))
                stored[param] = prior
    raw_stored = dict(stored)
    # Band pairs: a minimum width held on the pair itself, so a
    # band can never collapse to a point even when each end sits
    # inside its own single-value bounds.
    for (lo_param, hi_param), (min_width, ceiling) in \
            BAND_MIN_WIDTH.items():
        if lo_param in stored or lo_param in priors:
            lo_v = stored.get(lo_param, priors.get(lo_param))
            hi_v = stored.get(hi_param, priors.get(hi_param))
            if lo_v is not None and hi_v is not None:
                lo_v = sane_clamp(lo_param, lo_v)
                hi_v = sane_clamp(hi_param, hi_v)
                if hi_v - lo_v < min_width - 1e-9:
                    hi_v = min(ceiling, lo_v + min_width)
                    if hi_v - lo_v < min_width - 1e-9:
                        lo_v = hi_v - min_width
                    stored[lo_param] = lo_v
                    stored[hi_param] = hi_v
    out = {}
    for param, prior in priors.items():
        value = stored.get(param)
        value = prior if value is None else value
        clamped = sane_clamp(param, value)
        if clamped is not None and clamped != value:
            # One-time repair (v2.4.7): a stored value outside its
            # sane bounds is clamped back inside, in the record
            # itself, the first time a writing reader sees it.
            # Only the parameter value changes -- paper money and
            # trade history are never touched by this repair.
            value = clamped
        if create and param in raw_stored \
                and raw_stored[param] is not None \
                and value != raw_stored[param]:
            # The repair (single bound or band-pair widening)
            # changed a stored value: write the repaired value
            # back, once, so the record itself is sane.
            try:
                farm.ex(
                    "UPDATE edge_params SET value=?, "
                    "version=version+1 WHERE platform=? AND "
                    "variant=? AND param=?",
                    (value, platform, variant, param))
            except Exception:
                pass
        out[param] = value
    return out


def value_for(farm, platform, variant, param, create=False):
    """One learned value; falls back to the PRIOR when nothing is
    stored. Read-only unless create=True."""
    priors = PRIORS.get((platform, variant), {})
    if param not in priors:
        return None
    vals = params_for(farm, platform, variant, create=create)
    return vals.get(param, priors[param])


# ------------------------------------------------------------------
# The Kalshi live setup: its values live in the farm settings (the
# engines read them there), so the analyst reads and writes them
# there too. The PRIORS are the setup presets in trading.SETUPS.

def setup_values(farm):
    """The live setup's two owned values, or None for a value that
    was never set -- the analyst never invents a setup."""
    out = {"setup_name": farm.get_setting("trading_setup_name")}
    for key in ("min_edge_pct", "entry_minutes_left"):
        out[key] = _num(farm.get_setting("trading_" + key))
    return out


# ------------------------------------------------------------------
# The best-value computations. Each takes the recorded population
# as (gate value, graded outcome) pairs and the value currently
# in force, and returns the value the record totals best at. A
# different value comes back only when its total is STRICTLY
# greater than the current value's total; when the current value
# already totals best, it comes back unchanged and nothing is
# set. Outcomes are the record's own after-fee values throughout.

def _min_gate_best(pairs, current, empty_at=None):
    """Minimum gate: a judgement is admitted at bar b iff its
    recorded gate value is >= b. empty_at, when given, is a
    domain ceiling whose admitted set is empty (total 0) -- a
    candidate only where the domain itself supplies one.
    Returns (best_value, best_total, current_total, best_count).
    """
    totals = {}
    counts = {}

    def add(b):
        sel = [o for v, o in pairs if v >= b]
        totals[b] = sum(sel)
        counts[b] = len(sel)

    for value in sorted({v for v, _o in pairs} | {current}):
        add(value)
    if empty_at is not None and empty_at not in totals:
        totals[empty_at] = 0.0
        counts[empty_at] = 0
    cur_total = totals[current]
    best = max(totals, key=lambda b: (totals[b], counts[b], -b))
    if totals[best] > cur_total:
        return best, totals[best], cur_total, counts[best]
    return current, cur_total, cur_total, counts[current]


def _max_gate_best(pairs, current, empty_at=None):
    """Maximum gate: a judgement is admitted at cap c iff its
    recorded gate value is <= c. Mirror of _min_gate_best;
    empty_at is a domain floor whose admitted set is empty."""
    totals = {}
    counts = {}

    def add(c):
        sel = [o for v, o in pairs if v <= c]
        totals[c] = sum(sel)
        counts[c] = len(sel)

    for value in sorted({v for v, _o in pairs} | {current}):
        add(value)
    if empty_at is not None and empty_at not in totals:
        totals[empty_at] = 0.0
        counts[empty_at] = 0
    cur_total = totals[current]
    best = max(totals, key=lambda c: (totals[c], counts[c], c))
    if totals[best] > cur_total:
        return best, totals[best], cur_total, counts[best]
    return current, cur_total, cur_total, counts[current]


def _interval_best(pairs, cur_lo, cur_hi):
    """Band gate: a judgement is admitted iff lo <= value <= hi.
    The best band is the contiguous run of recorded judgements,
    in value order, whose outcomes total the most (the widest
    such run on a tie, then the lowest start). Returns
    (lo, hi, best_total, current_total), or None with no pairs.
    """
    if not pairs:
        return None
    ordered = sorted(pairs)
    cur_total = sum(o for v, o in ordered if cur_lo <= v <= cur_hi)
    best = None            # (total, length, -start, lo, hi)
    run_sum = 0.0
    run_start = 0
    for i, (value, outcome) in enumerate(ordered):
        if run_sum < 0:
            run_sum = 0.0
            run_start = i
        run_sum += outcome
        cand = (run_sum, i - run_start + 1, -run_start,
                ordered[run_start][0], value)
        if best is None or cand[:3] > best[:3]:
            best = cand
    if best is not None and best[0] > cur_total:
        return best[3], best[4], best[0], cur_total
    return cur_lo, cur_hi, cur_total, cur_total


def _grouped_best(pairs, current):
    """Grouped values: each distinct recorded value carries its
    own realized total. Returns (best_value, best_total,
    current_total, best_count); the current value's total is 0
    when nothing was ever recorded at it."""
    totals = {}
    counts = {}
    for value, outcome in pairs:
        totals[value] = totals.get(value, 0.0) + outcome
        counts[value] = counts.get(value, 0) + 1
    cur_total = totals.get(current, 0.0)
    if not totals:
        return current, 0.0, cur_total, 0
    best = max(totals, key=lambda v: (totals[v], -v))
    if totals[best] > cur_total:
        return best, totals[best], cur_total, counts[best]
    return current, cur_total, cur_total, counts.get(current, 0)


# ------------------------------------------------------------------
# The graded-record collectors. Every collector reads the FULL
# record: a value is set from everything the platform has graded,
# every review -- there is no evidence watermark and no minimum
# count anywhere in this module.

def _json_obj(text):
    try:
        out = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _kalshi_pairs(farm):
    """The Kalshi setup's graded record: (edge, per-contract
    outcome) and (seconds_left, per-contract outcome) pairs.
    Settled picks contribute pnl / filled; refused picks
    contribute their shadow grade per ticket, and count as the
    BAR's refusals only when the edge recorded on the pick was
    below the bar recorded on the pick."""
    lanes = PLATFORM_LANES["kalshi"]
    marks = ",".join("?" * len(lanes))
    rows = farm.q(
        "SELECT state, pnl, shadow_pnl, edge, filled, numbers "
        "FROM dynamic_picks WHERE lane IN (%s)" % marks,
        tuple(lanes))
    edge_pairs = []
    window_pairs = []
    settled = refused = 0
    for row in rows:
        numbers = _json_obj(row["numbers"])
        edge = _num(row["edge"])
        seconds = _num(numbers.get("seconds_left"))
        if row["state"] in ("settled", "closed") \
                and row["pnl"] is not None:
            filled = _num(row["filled"])
            unit = (row["pnl"] / filled
                    if filled and filled > 0 else row["pnl"])
            settled += 1
            if edge is not None:
                edge_pairs.append((edge, unit))
            if seconds is not None:
                window_pairs.append((seconds, unit))
        elif row["state"] == "refused" \
                and row["shadow_pnl"] is not None:
            unit = row["shadow_pnl"]
            bar_then = _num(numbers.get("min_edge"))
            if edge is not None and bar_then is not None \
                    and edge < bar_then:
                edge_pairs.append((edge, unit))
                refused += 1
            if seconds is not None:
                window_pairs.append((seconds, unit))
    return {"edge": edge_pairs, "window": window_pairs,
            "settled": settled, "refused": refused}


def _registered_pairs(farm):
    """The registered lanes' graded record from learning_outcomes:
    taken trades closed per contract, plus non-taken rows the
    learning bench graded whose edge was at or under the bar
    recorded on the row (the bar's own refusals)."""
    from .shadow import KALSHI_T10, KALSHI_T12
    try:
        rows = farm.q(
            "SELECT outcome_kind, state, pnl, edge, quantity,"
            " base_edge_bar FROM learning_outcomes"
            " WHERE variant_id IN (?,?) AND lane='kalshi'",
            (KALSHI_T12, KALSHI_T10))
    except Exception:
        rows = []
    pairs = []
    taken = refused = 0
    for row in rows:
        edge = _num(row["edge"])
        if row["pnl"] is None or edge is None:
            continue
        qty = _num(row["quantity"])
        unit = (row["pnl"] / qty if qty and qty > 0
                else row["pnl"])
        if row["outcome_kind"] == "taken":
            if row["state"] != "closed":
                continue
            pairs.append((edge, unit))
            taken += 1
        else:
            bar_then = _num(row["base_edge_bar"])
            if bar_then is not None and edge > bar_then:
                continue
            pairs.append((edge, unit))
            refused += 1
    return {"pairs": pairs, "taken": taken, "refused": refused}


def _candidate_rows(farm):
    """Polymarket's graded record: the latest candidate judgement
    per market per day from polymarket_candidate_history, graded
    by the market's recorded outcome in polymarket_shadow.
    would is the per-share pnl after the taker fee at the
    recorded ask -- the same arithmetic the lane's own shadow
    grading uses."""
    from . import polymarket as pm
    try:
        graded = farm.q(
            "SELECT market_id, outcome, graded_ts FROM "
            "polymarket_shadow WHERE graded_ts IS NOT NULL "
            "AND outcome IS NOT NULL")
        history = farm.q(
            "SELECT market_id, ts, side, model_prob, ask, edge,"
            " reason, numbers FROM polymarket_candidate_history "
            "ORDER BY ts")
    except Exception:
        return []
    outcomes = {}
    for row in graded:
        prev = outcomes.get(row["market_id"])
        if prev is None or (row["graded_ts"] or 0) \
                > (prev["graded_ts"] or 0):
            outcomes[row["market_id"]] = row
    latest = {}
    for row in history:
        if row["market_id"] not in outcomes:
            continue
        day = int((row["ts"] or 0) // 86400)
        latest[(row["market_id"], day)] = row   # ts order: the
        # last judgement of the day is the one that stands
    out = []
    for row in latest.values():
        side = row["side"]
        ask = _num(row["ask"])
        prob = _num(row["model_prob"])
        if side not in ("yes", "no") or ask is None \
                or not (0 < ask < 1) or prob is None:
            continue
        numbers = _json_obj(row["numbers"])
        fee_rate = _num(numbers.get("fee_rate")) or 0.0
        fee = pm.taker_fee(1.0, ask, fee_rate)
        yes_won = outcomes[row["market_id"]]["outcome"] >= 0.5
        won = yes_won if side == "yes" else not yes_won
        out.append({
            "ts": row["ts"], "side": side, "prob": prob,
            "ask": ask, "edge": _num(row["edge"]),
            "would": (1.0 if won else 0.0) - ask - fee,
            "liquidity": _num(numbers.get("liquidity")),
            "fee_rate": fee_rate, "numbers": numbers,
            "busy": "already has Polymarket paper money working"
                    in (row["reason"] or ""),
        })
    return out


def _sigma_death(cand):
    """The volatility stress at which this candidate's robust
    edge reaches zero, recomputed from its recorded inputs with
    the lane's own model: robust probability is the worse of the
    down/up stressed probabilities, and robust edge falls as the
    stress grows, so the death point is found by bisection on
    the physical domain [0, 1] (the down-factor 1 - sigma cannot
    go below 0). The 60 iterations are the solver's precision,
    not a governing value. Returns None when the recorded inputs
    cannot be replayed."""
    from . import polymarket as pm
    numbers = cand["numbers"]
    kind = numbers.get("kind")
    spot = _num(numbers.get("spot"))
    strike = _num(numbers.get("strike"))
    vol = _num(numbers.get("vol_daily"))
    days = _num(numbers.get("days"))
    if kind is None or spot is None or strike is None \
            or vol is None or days is None \
            or spot <= 0 or strike <= 0 or vol <= 0:
        return None
    days = max(days, 0.01)

    def robust_edge(sigma):
        probs = []
        for factor in (1.0 - sigma, 1.0 + sigma):
            p = pm.model_probability(kind, spot, strike,
                                     vol * factor, days)
            if p is None:
                return None
            probs.append(p if cand["side"] == "yes" else 1.0 - p)
        return pm.PolymarketLane._edge(min(probs), cand["ask"],
                                       cand["fee_rate"])

    base = robust_edge(0.0)
    if base is None:
        return None
    if base <= 0:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2.0
        value = robust_edge(mid)
        if value is None:
            return None
        if value > 0:
            lo = mid
        else:
            hi = mid
    return lo


def _coin_pairs(farm):
    """Coins' graded record from settled coin picks: per gate,
    (recorded gate value, realized pnl dollars) pairs. Settled
    only -- coin refusals carry no honest grade (see the module
    docstring). The move-share pairs carry each pick's own
    break-even share: the share of the typical move at which the
    pick's recorded costs exactly consumed the promised move.
    """
    lanes = PLATFORM_LANES["coins"]
    marks = ",".join("?" * len(lanes))
    rows = farm.q(
        "SELECT pnl, numbers FROM dynamic_picks WHERE lane IN "
        "(%s) AND state IN ('settled','closed') "
        "AND pnl IS NOT NULL" % marks, tuple(lanes))
    out = {"volume": [], "spread": [], "atr": [], "share": [],
           "settled": 0}
    for row in rows:
        numbers = _json_obj(row["numbers"])
        pnl = float(row["pnl"])
        out["settled"] += 1
        volume = _num(numbers.get("volume_usd"))
        if volume is not None:
            out["volume"].append((volume, pnl))
        spread = _num(numbers.get("spread"))
        if spread is not None:
            out["spread"].append((spread, pnl))
        atr = _num(numbers.get("volatility"))
        if atr is None:
            atr = _num(numbers.get("atr_pct"))
        if atr is not None:
            out["atr"].append((atr, pnl))
        plan = numbers.get("horizon_plan")
        if isinstance(plan, dict):
            cost = _num(plan.get("cost_pct"))
            typical = _num(plan.get("typical_move_pct"))
            if cost is not None and typical is not None \
                    and typical > 0:
                out["share"].append((cost / typical, pnl))
    return out


def _campaign_pairs(farm):
    """Closed spot campaigns: (recorded parameter value, realized
    dollars) pairs for the entry offset (params.cfg) and the ATR
    stop (params.horizon_plan) -- the values that were actually
    run, graded by what the campaigns actually made."""
    try:
        rows = farm.q(
            "SELECT params, realized FROM spot_campaigns "
            "WHERE state='CLOSED' AND realized IS NOT NULL")
    except Exception:
        rows = []
    out = {"offset": [], "stop": [], "closed": 0}
    for row in rows:
        params = _json_obj(row["params"])
        realized = float(row["realized"])
        out["closed"] += 1
        cfg = params.get("cfg")
        if isinstance(cfg, dict):
            offset = _num(cfg.get("entry_atr_offset"))
            if offset is not None:
                out["offset"].append((offset, realized))
        plan = params.get("horizon_plan")
        if isinstance(plan, dict):
            stop = _num(plan.get("stop_atr"))
            if stop is not None:
                out["stop"].append((stop, realized))
    return out


# ------------------------------------------------------------------
# The analyst. One per platform, run by the history cycle next to
# the allocation analyst; every adjustment lands in the same
# allocation_adjustments record those adjustments use.

def _evidence(record, current_line, best_line):
    """The evidence pack behind a set: what the record is, what
    it totals at the value in force, and what it totals at the
    value being set. Quoted verbatim into the adjustments
    record so any move can be audited from it."""
    return {"record": record,
            "at_the_current_value": current_line,
            "at_the_set_value": best_line,
            "set": "set directly to the value the full graded "
                   "record totals best at -- no step, cap, range "
                   "or evidence count stands between the record "
                   "and the setting"}


class EdgeAnalyst:
    """Reviews one platform's edge demands against its full
    graded record and sets each to the value that record totals
    best at."""

    def __init__(self, farm, platform):
        self.farm = farm
        self.platform = platform

    # -- the one write path --------------------------------------
    def _adjust(self, variant, param, before, target, evidence,
                reason, now, apply):
        if param == "min_edge_pct":
            lo, hi = 0.0, 100.0        # a percent: the domain
            # itself bounds it, nothing else does
        elif param == "entry_minutes_left":
            lo, hi = 0, None           # a count of minutes: the
            # domain's only bound is that time is not negative
        else:
            lo, hi = DOMAIN.get(param, (None, None))
        target = _clamp(float(target), lo, hi)
        # Sane bounds bind every set, not only repairs: a learned
        # value is never written outside them (v2.4.7, audit §2.1).
        target = sane_clamp(param, target)
        if param in INT_PARAMS:
            target = int(round(target))
            if target == int(before):
                return None
        else:
            target = round(target, 6)
            if abs(target - before) < 1e-9:
                return None
        evidence = dict(evidence, variant=variant)
        self.farm.ex(
            "INSERT INTO allocation_adjustments(ts,platform,param,"
            "before_value,after_value,evidence,reason) "
            "VALUES(?,?,?,?,?,?,?)",
            (now, self.platform, param, before, target,
             json.dumps(evidence, default=str), reason))
        apply(target)
        return {"param": param, "before": before, "after": target,
                "reason": reason}

    def _apply_param(self, variant, param, now):
        def apply(target):
            self.farm.ex(
                "UPDATE edge_params SET value=?, updated_ts=?, "
                "version=version+1 WHERE platform=? AND variant=? "
                "AND param=?",
                (target, now, self.platform, variant, param))
        return apply

    def _review_row(self, variant, now, summary):
        self.farm.ex(
            "INSERT INTO edge_reviews(ts,platform,variant,summary) "
            "VALUES(?,?,?,?)", (now, self.platform, variant, summary))

    # -- Kalshi: the live setup ----------------------------------
    def _review_kalshi_setup(self, now):
        rec = _kalshi_pairs(self.farm)
        live = setup_values(self.farm)
        moved = []
        if live["min_edge_pct"] is None:
            self._review_row("setup", now,
                             "No live setup values yet; nothing "
                             "owned until a setup is picked.")
            return moved
        before = live["min_edge_pct"]
        record = ("%d graded judgements (%d settled, %d "
                  "bar-refused graded), outcomes per contract "
                  "after fees"
                  % (len(rec["edge"]), rec["settled"],
                     rec["refused"]))
        if rec["edge"]:
            cur_frac = before / 100.0
            best, best_total, cur_total, best_n = _min_gate_best(
                rec["edge"], cur_frac, empty_at=1.0)
            if best != cur_frac:
                cur_n = sum(1 for v, _o in rec["edge"]
                            if v >= cur_frac)
                evidence = _evidence(
                    record,
                    "%.2f%% bar: %+.4f per contract over %d "
                    "admitted" % (before, cur_total, cur_n),
                    "%.2f%% bar: %+.4f per contract over %d "
                    "admitted" % (best * 100.0, best_total, best_n))
                adj = self._adjust(
                    "setup", "min_edge_pct", before, best * 100.0,
                    evidence,
                    "The full graded record totals best at a "
                    "%.2f%% bar (%+.4f per contract over %d "
                    "admitted judgements, against %+.4f at the "
                    "current %.2f%%), so the setup bar is set to "
                    "%.2f%%."
                    % (best * 100.0, best_total, best_n, cur_total,
                       before, best * 100.0),
                    now, lambda t: self.farm.set_setting(
                        "trading_min_edge_pct", repr(t)))
                if adj:
                    moved.append(adj)
        entry = live["entry_minutes_left"]
        if entry is not None and rec["window"]:
            wpairs = [(math.ceil(s / 60.0), unit)
                      for s, unit in rec["window"]]
            cur_w = int(entry)
            best_w, best_total, cur_total, best_n = \
                _max_gate_best(wpairs, cur_w)
            if best_w != cur_w:
                cur_n = sum(1 for v, _o in wpairs if v <= cur_w)
                evidence = _evidence(
                    "%d graded judgements with a recorded "
                    "decision time, outcomes per contract after "
                    "fees" % len(wpairs),
                    "%d minutes left: %+.4f per contract over %d "
                    "admitted" % (cur_w, cur_total, cur_n),
                    "%d minutes left: %+.4f per contract over %d "
                    "admitted" % (best_w, best_total, best_n))
                adj = self._adjust(
                    "setup", "entry_minutes_left", entry,
                    float(best_w), evidence,
                    "Picks decided with %d minutes left total "
                    "best (%+.4f per contract over %d admitted, "
                    "against %+.4f at the current %d), so the "
                    "setup's entry window is set to %d minutes."
                    % (best_w, best_total, best_n, cur_total,
                       cur_w, best_w),
                    now, lambda t: self.farm.set_setting(
                        "trading_entry_minutes_left", str(int(t))))
                if adj:
                    moved.append(adj)
        self._review_row(
            "setup", now,
            "Setup bar %.2f%% (%d settled, %d bar-refused "
            "graded); %d adjustment(s)."
            % (before, rec["settled"], rec["refused"], len(moved)))
        return moved

    # -- Kalshi: the pre-registered lane --------------------------
    def _review_kalshi_registered(self, now):
        variant = "registered"
        rec = _registered_pairs(self.farm)
        cur = params_for(self.farm, "kalshi", variant)
        moved = []
        before = cur["edge_bar"]
        if rec["pairs"]:
            best, best_total, cur_total, best_n = _min_gate_best(
                rec["pairs"], before, empty_at=1.0)
            if best != before:
                cur_n = sum(1 for v, _o in rec["pairs"]
                            if v >= before)
                evidence = _evidence(
                    "%d graded outcomes (%d taken, %d graded "
                    "non-taken), per contract after fees"
                    % (len(rec["pairs"]), rec["taken"],
                       rec["refused"]),
                    "%.1f-cent bar: %+.4f per contract over %d "
                    "admitted" % (before * 100, cur_total, cur_n),
                    "%.1f-cent bar: %+.4f per contract over %d "
                    "admitted" % (best * 100, best_total, best_n))
                adj = self._adjust(
                    variant, "edge_bar", before, best, evidence,
                    "The registered lanes' full graded record "
                    "totals best at a %.1f-cent bar (%+.4f per "
                    "contract over %d admitted, against %+.4f at "
                    "the current %.1f cents), so the bar is set "
                    "to %.1f cents."
                    % (best * 100, best_total, best_n, cur_total,
                       before * 100, best * 100),
                    now, self._apply_param(variant, "edge_bar", now))
                if adj:
                    moved.append(adj)
        self._review_row(
            variant, now,
            "Registered bar %.1f cents (%d taken, %d graded "
            "non-taken); %d adjustment(s)."
            % (before * 100, rec["taken"], rec["refused"],
               len(moved)))
        return moved

    # -- Polymarket ------------------------------------------------
    def _review_polymarket(self, now):
        variant = "main"
        cands = _candidate_rows(self.farm)
        cur = params_for(self.farm, "polymarket", variant)
        moved = []
        if not cands:
            self._review_row(
                variant, now,
                "No graded candidate record yet; Polymarket's "
                "bars stay at their priors.")
            return moved
        record = ("%d graded candidate judgements, would-be pnl "
                  "per share after the taker fee" % len(cands))

        def gate(param, pairs, best_of, describe, mode):
            before = cur[param]
            best, best_total, cur_total, best_n = best_of(
                pairs, before)
            if best == before:
                return
            if mode == "min":
                cur_n = sum(1 for v, _o in pairs if v >= before)
            elif mode == "max":
                cur_n = sum(1 for v, _o in pairs if v <= before)
            else:
                cur_n = sum(1 for v, _o in pairs if v == before)
            evidence = _evidence(
                record,
                "%s: %+.4f per share over %d admitted"
                % (describe(before), cur_total, cur_n),
                "%s: %+.4f per share over %d admitted"
                % (describe(best), best_total, best_n))
            adj = self._adjust(
                variant, param, before, best, evidence,
                "Polymarket's full graded candidate record "
                "totals best at %s (%+.4f per share over %d "
                "admitted, against %+.4f at the current %s), so "
                "the value is set there."
                % (describe(best), best_total, best_n, cur_total,
                   describe(before)),
                now, self._apply_param(variant, param, now))
            if adj:
                moved.append(adj)
                cur[param] = adj["after"]

        edge_pairs = [(c["edge"], c["would"]) for c in cands
                      if c["edge"] is not None]
        if edge_pairs:
            gate("edge_bar", edge_pairs,
                 lambda p, b: _min_gate_best(p, b, empty_at=1.0),
                 lambda v: "a %.1f-cent edge bar" % (v * 100),
                 "min")
        band_pairs = [(c["prob"], c["would"]) for c in cands]
        band = _interval_best(band_pairs, cur["prob_band_lo"],
                              cur["prob_band_hi"])
        if band is not None:
            lo, hi, best_total, cur_total = band
            if (lo, hi) != (cur["prob_band_lo"],
                            cur["prob_band_hi"]):
                evidence = _evidence(
                    record,
                    "band %.2f-%.2f: %+.4f per share"
                    % (cur["prob_band_lo"], cur["prob_band_hi"],
                       cur_total),
                    "band %.2f-%.2f: %+.4f per share"
                    % (lo, hi, best_total))
                for param, target in (("prob_band_lo", lo),
                                      ("prob_band_hi", hi)):
                    if target != cur[param]:
                        adj = self._adjust(
                            variant, param, cur[param], target,
                            evidence,
                            "The graded candidates' outcomes total "
                            "best inside the probability band "
                            "%.2f-%.2f (%+.4f per share, against "
                            "%+.4f inside the current %.2f-%.2f), "
                            "so the band's %s end is set to %.2f."
                            % (lo, hi, best_total, cur_total,
                               cur["prob_band_lo"],
                               cur["prob_band_hi"],
                               "low" if param == "prob_band_lo"
                               else "high", target),
                            now, self._apply_param(variant, param,
                                                   now))
                        if adj:
                            moved.append(adj)
                            cur[param] = adj["after"]
        deaths = []
        for c in cands:
            death = _sigma_death(c)
            if death is not None:
                deaths.append((death, c["would"]))
        if deaths:
            gate("vol_robust", deaths,
                 lambda p, b: _min_gate_best(p, b, empty_at=1.0),
                 lambda v: "a %.0f%% volatility stress"
                 % (v * 100), "min")
        liq_pairs = [(c["liquidity"], c["would"]) for c in cands
                     if c["liquidity"] is not None]
        if liq_pairs:
            gate("scan_liquidity", liq_pairs, _min_gate_best,
                 lambda v: "a $%s scan liquidity floor"
                 % format(v, ",.0f"), "min")
        # The open-per-coin count: an exact two-value comparison
        # over the candidates judged while the current count has
        # been in force (since this value's last adjustment).
        row = self.farm.one(
            "SELECT MAX(ts) AS t FROM allocation_adjustments "
            "WHERE platform='polymarket' AND "
            "param='max_open_per_coin'")
        since = float(row["t"]) if row and row["t"] is not None \
            else 0.0
        regime = [c for c in cands if (c["ts"] or 0) > since]
        busy = [c for c in regime if c["busy"]]
        busy_net = sum(c["would"] for c in busy)
        if busy and busy_net > 0:
            before = cur["max_open_per_coin"]
            admitted = sum(c["would"] for c in regime
                           if not c["busy"])
            evidence = _evidence(
                "%d graded candidates judged under the current "
                "count of %d open trade(s) per coin"
                % (len(regime), int(before)),
                "%d open per coin: %+.4f per share over %d "
                "admitted" % (int(before), admitted,
                              len(regime) - len(busy)),
                "%d open per coin: %+.4f per share over %d "
                "admitted -- the %d candidates the count turned "
                "away graded %+.4f"
                % (int(before) + 1, admitted + busy_net,
                   len(regime), len(busy), busy_net))
            adj = self._adjust(
                variant, "max_open_per_coin", before, before + 1,
                evidence,
                "The count of %d open trade(s) per coin turned "
                "away %d graded candidates worth %+.4f per share; "
                "with them admitted the record totals %+.4f "
                "against %+.4f, so the count is set to %d."
                % (int(before), len(busy), busy_net,
                   admitted + busy_net, admitted, int(before) + 1),
                now, self._apply_param(variant, "max_open_per_coin",
                                       now))
            if adj:
                moved.append(adj)
                cur["max_open_per_coin"] = adj["after"]
        self._review_row(
            variant, now,
            "Polymarket bars reviewed: %d graded candidates, %d "
            "adjustment(s)." % (len(cands), len(moved)))
        return moved

    # -- Coins ------------------------------------------------------
    def _review_coins(self, now):
        variant = "spot"
        picks = _coin_pairs(self.farm)
        camps = _campaign_pairs(self.farm)
        cur = params_for(self.farm, "coins", variant)
        moved = []
        if not picks["settled"] and not camps["closed"]:
            self._review_row(
                variant, now,
                "No settled coin record yet; the coin gates stay "
                "at their priors.")
            return moved
        record = ("%d settled coin picks and %d closed campaigns, "
                  "realized dollars after fees"
                  % (picks["settled"], camps["closed"]))

        def gate(param, pairs, best_of, describe, mode):
            before = cur[param]
            best, best_total, cur_total, best_n = best_of(
                pairs, before)
            if best == before:
                return
            if mode == "min":
                cur_n = sum(1 for v, _o in pairs if v >= before)
            elif mode == "max":
                cur_n = sum(1 for v, _o in pairs if v <= before)
            else:
                cur_n = sum(1 for v, _o in pairs if v == before)
            evidence = _evidence(
                record,
                "%s: %+.2f over %d admitted"
                % (describe(before), cur_total, cur_n),
                "%s: %+.2f over %d admitted"
                % (describe(best), best_total, best_n))
            adj = self._adjust(
                variant, param, before, best, evidence,
                "The coins' full settled record totals best at "
                "%s (%+.2f over %d admitted, against %+.2f at "
                "the current %s), so the value is set there."
                % (describe(best), best_total, best_n, cur_total,
                   describe(before)),
                now, self._apply_param(variant, param, now))
            if adj:
                moved.append(adj)
                cur[param] = adj["after"]

        if picks["volume"]:
            gate("scan_min_volume", picks["volume"],
                 _min_gate_best,
                 lambda v: "a $%s scan volume floor"
                 % format(v, ",.0f"), "min")
        if picks["spread"]:
            gate("scan_max_spread_pct",
                 [(s * 100.0, pnl) for s, pnl in picks["spread"]],
                 lambda p, b: _max_gate_best(p, b, empty_at=0.0),
                 lambda v: "a %.2f%% scan spread cap" % v, "max")
            gate("candidate_max_spread", picks["spread"],
                 lambda p, b: _max_gate_best(p, b, empty_at=0.0),
                 lambda v: "a %.1f%% candidate spread cap"
                 % (v * 100), "max")
        if picks["atr"]:
            band = _interval_best(picks["atr"],
                                  cur["scan_atr_lo_pct"],
                                  cur["scan_atr_hi_pct"])
            if band is not None:
                lo, hi, best_total, cur_total = band
                if (lo, hi) != (cur["scan_atr_lo_pct"],
                                cur["scan_atr_hi_pct"]):
                    evidence = _evidence(
                        record,
                        "ATR band %.2f%%-%.2f%%: %+.2f"
                        % (cur["scan_atr_lo_pct"],
                           cur["scan_atr_hi_pct"], cur_total),
                        "ATR band %.2f%%-%.2f%%: %+.2f"
                        % (lo, hi, best_total))
                    for param, target in (
                            ("scan_atr_lo_pct", lo),
                            ("scan_atr_hi_pct", hi)):
                        if target != cur[param]:
                            adj = self._adjust(
                                variant, param, cur[param], target,
                                evidence,
                                "Settled coin picks total best "
                                "inside the ATR band %.2f%%-%.2f%% "
                                "(%+.2f, against %+.2f inside the "
                                "current %.2f%%-%.2f%%), so the "
                                "band's %s end is set to %.2f%%."
                                % (lo, hi, best_total, cur_total,
                                   cur["scan_atr_lo_pct"],
                                   cur["scan_atr_hi_pct"],
                                   "low" if param
                                   == "scan_atr_lo_pct"
                                   else "high", target),
                                now, self._apply_param(variant,
                                                       param, now))
                            if adj:
                                moved.append(adj)
                                cur[param] = adj["after"]
        if picks["share"]:
            gate("setup_move_share", picks["share"],
                 _min_gate_best,
                 lambda v: "a setup move share of %.2f" % v, "min")
        if camps["offset"]:
            gate("entry_atr_offset", camps["offset"],
                 _grouped_best,
                 lambda v: "an entry offset of %.2f ATR" % v,
                 "group")
        if camps["stop"]:
            gate("stop_atr", camps["stop"], _grouped_best,
                 lambda v: "a stop of %.1f ATR" % v, "group")
        self._review_row(
            variant, now,
            "Coin gates reviewed: %d settled picks, %d closed "
            "campaigns, %d adjustment(s)."
            % (picks["settled"], camps["closed"], len(moved)))
        return moved

    # -- dispatch ---------------------------------------------------
    def review(self, now):
        ensure_schema(self.farm)
        if self.platform == "kalshi":
            return (self._review_kalshi_setup(now)
                    + self._review_kalshi_registered(now))
        if self.platform == "polymarket":
            return self._review_polymarket(now)
        if self.platform == "coins":
            return self._review_coins(now)
        return []


def review_all(farm, now, force=False):
    """One pass over every platform's edge demands, run by the
    history cycle beside the allocation review. The trigger is
    the evidence event (force=True from history_cycle the
    moment new graded material lands); REVIEW_THROTTLE is the
    backstop cadence for evidence that arrived without an
    event. Returns {platform: [adjustments]}."""
    ensure_schema(farm)
    last = _num(farm.get_setting("edge_last_review")) or 0.0
    if not force and now - last < REVIEW_THROTTLE:
        return {}
    farm.set_setting("edge_last_review", repr(now))
    out = {}
    for platform in PLATFORMS:
        try:
            out[platform] = EdgeAnalyst(farm, platform).review(now)
        except Exception as e:
            # A failed analyst review is recorded, never silently
            # an empty move list (audit 2026-12-20): the sibling
            # analysts (allocation, governor, packet counters)
            # all surface their per-platform errors in their
            # result dicts; this one swallowed them, so a broken
            # edge analyst looked exactly like a healthy one that
            # chose not to move -- a worker failing in silence in
            # the money path.
            out[platform] = {"error": "%s: %s"
                             % (type(e).__name__, e)}
    return out


def analyst_status(farm):
    """Plain-language lines for the Learning screen: what the edge
    analyst currently demands on each platform, and its latest
    review."""
    lines = []
    try:
        ensure_schema(farm)
        live = setup_values(farm)
        if live["min_edge_pct"] is not None:
            lines.append(
                "Kalshi setup: demands %.2f%% edge, decides with "
                "%s minutes left (learned; the preset was only the "
                "starting point)."
                % (live["min_edge_pct"],
                   int(live["entry_minutes_left"])
                   if live["entry_minutes_left"] is not None
                   else "?"))
        for platform, variant in (("kalshi", "registered"),
                                  ("polymarket", "main"),
                                  ("coins", "spot")):
            vals = params_for(farm, platform, variant, create=False)
            if not vals:
                continue
            shown = ", ".join("%s %s" % (k, round(v, 4))
                              for k, v in sorted(vals.items()))
            lines.append("%s %s: %s." % (platform.title(), variant,
                                         shown))
            row = farm.one(
                "SELECT summary FROM edge_reviews WHERE platform=? "
                "AND variant=? ORDER BY id DESC LIMIT 1",
                (platform, variant))
            if row:
                lines.append("  Last review: %s" % row["summary"])
    except Exception:
        pass
    return lines
