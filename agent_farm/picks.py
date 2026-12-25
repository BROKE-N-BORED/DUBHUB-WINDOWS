"""Dynamic budget and a hierarchy of roles for every pick. Paper only.

your correction, 2026-12-15: not fixed pots, and a role hierarchy
whose functions flow for profitability and accuracy, including a
sizing role that judges what to pay into a trade. Every candidate is
persisted and walked through named roles in order; each role has one
job, records pass or refuse with plain reason and numbers, and any
veto stops the pick. Deterministic code owns all math; a local model
may only explain a finished record, never decide.

Honest limit, stated in the UI too: this chain cannot ensure profit.
It refuses picks that do not clear profitability and accuracy gates
after fees, and sizes the rest by best estimated size under caps.
No account, no key, no real order code.
"""
from .timeutil import local_date, local_datetime
import json
import math
import re
import time
from datetime import datetime

from .control import (PROVEN_NEGATIVE_MIN_TRADES, candidate_variant,
                      coin_variant_id, entries_held, kalshi_variant_id,
                      paper_capital_verdict)
from .money import (executable_sell, kalshi_taker_fee,
                    pick_close_ts, polymarket_taker_fee,
                    migrate_unified_money, unified_money,
                    chosen_vault_pct)
from . import ev as ev_mod
from .records import (TRADE_RECORDS_KEEPER, TRADE_SCHEMA,
                      assign_trade_keeper, sync_trade_record)
from .trading import (POLL_SECONDS, SETUPS, book_asks, fnum, taker_fee,
                      time_left_bucket, walk_book)

# Old role names keep their exact spelling, so saved records and the
# app keep reading the same way; the new checks sit between them.
ROLES = ("Coordinator", "Eyes/Data", "Data Check", "Scanner",
         "Market State", "Timeframe", "Analyst/Fair Value",
         "Timing/Opportunity", "Strategy", "Fees/Liquidity",
         "Accuracy/History", "Portfolio", "Risk", "Sizing/Allocator",
         "Exit Manager", "Paper Execution", "Grader",
         "Memory/Dreaming")
MAIN_RULE = "Dynamic swarm"   # judged every poll, no fixed minute
# Honesty bounds, derived from the lane's own poll cadence (the
# same cadence + drift the priority recheck uses in trading.py):
# a price may be one full poll cycle old plus the half-cycle of
# drift a crowded minute is allowed, and the spot and the book
# must sit inside that same half-cycle drift of each other.
# They are stated from POLL_SECONDS so they move with the
# cadence itself instead of standing as separate numbers.
DATA_MAX_AGE = POLL_SECONDS + POLL_SECONDS // 2   # 90 at a 60s poll
DATA_MAX_APART = POLL_SECONDS // 2                # 30 at a 60s poll
# The real order book is the truth, not the shown quote. Live
# evidence (62 refused picks read back 2026-12-15): the quote in
# Kalshi's markets reply lagged the book fetched seconds later by
# 3.6 to 96.2 cents (median 7), while every book itself was tight
# (spread 0.1-1 cent), uncrossed, and minutes of spot feeds were
# 2-8 seconds old at the book. The old 3-cent quote/book veto was
# killing fresh books for a lagging display price that no gate
# ever traded on -- side, ask, depth, edge and fill all come from
# the book. Over 3 cents is now only where the record starts
# saying "the quote lagged" out loud; what still refuses is a
# stale or mismatched book or spot, an old feed, spot and book too
# far apart, a crossed or empty book, or another market's data.
QUOTE_BOOK_MAX_DIFF = 0.03    # over this, the lag is named, not a veto
FIELDS = {
    "allowance": "total fake allowance in dollars",
    "vault_pct": "percent of each fake win swept to the vault, only if chosen",
}
# Old global strategy keys may exist in an old database. They are
# historical settings only: no new pick reads them.
LEGACY_GLOBAL_FIELDS = ("per_trade", "exposure", "trade_loss_pct",
                        "profit_pct", "correlation")
# The Records Keeper is in every pick's fundamental core crew, but
# it is not a trading gate with a sequence number: it is assigned in
# the same transaction that creates the pick (no keeper, no pick),
# owns that trade's complete ordered record, and reports to the main
# coordinator's keeper. ROLES keeps its saved gate order unchanged.
RECORDS_KEEPER = TRADE_RECORDS_KEEPER
CORE_PICK_CREW = ROLES + (RECORDS_KEEPER,)
# Judging is local math over data already in hand -- no network -- so
# it gets a hard budget of its own, and a batch judged for a minute
# check must also leave the minute room to commit and report. The
# scheduled minute is killed at 60 seconds; live coin batches that
# started judging around second 50 used to die inside it.
EVALUATE_BUDGET_SECONDS = 20.0
MINUTE_JUDGE_DEADLINE_SECONDS = 54.0
# A visible 'judging' row can no longer be work in progress: a batch
# is one transaction, invisible until it commits whole. What is
# visible is legacy or crashed work, and one poll cycle plus the
# half-cycle drift is past the minute kill plus margin, so no live
# check is ever cut off by it.
JUDGING_STALE_SECONDS = POLL_SECONDS + DATA_MAX_APART
KELLY_FRACTION = 0.5      # half Kelly on a conservative chance.
# 2026-12-16: quarter Kelly, an evidence shrink, proof, timing and
# a distrust cut compounded under a hidden $30 binary budget and
# produced $0.87-$8.20 trades on a $1,000 test. The chance is
# already conservative (calibrated, market-shrunk, uncertainty
# haircut, edge bar charged), so half Kelly is the size, learning
# / evidence / timing move it once each inside sane bounds, the
# shown per-trade cap is the only full-stake cap, and a passing
# pick is floored at money.meaningful_minimum or refused plainly.
DEPTH_SHARE = 0.50        # half of depth at the gate; fill queue haircut still applies
# 2026-12-15 evening audit fixes. A binary 15-minute stop was
# already 2-3x blown through at first sight, 3/3 times, so binary
# size is the FULL stake at risk, never the stop dollars; an
# expected profit that is a large share of the stake is a distrust
# signal that shrinks size, not a reason to size up; displayed
# depth gets a queue haircut and whole tickets only.
EXPECTED_STAKE_DISTRUST = 0.60
QUEUE_HAIRCUT = 0.20
# Consecutive-loss brake, per lane and length, NEVER a daily-loss
# stop. These are a labelled safe TEST default, not your final
# numbers: dyn_brake_losses / dyn_brake_cooldown_timeframes in
# settings change them, and the pick record says which was used.
BRAKE_TEST_DEFAULT = {"losses": 3, "cooldown_timeframes": 2.0,
                      "label": "safe test default, not your final "
                               "number -- changeable in settings"}
# A coin clearance must clear fees, spread, slippage, the typed
# margin AND this real bar; +0.021% used to "pass" a 0.00% bar.
COIN_EDGE_BAR_FLOOR = 0.0015
# you, 2026-12-16: a fast signal must not become a day-long
# hold, and the fix must not be so extreme it breaks the lane.
# New coin time limits therefore come from the signal's own
# timeframe (see coin_horizon_plan), and a new directional
# binary is only entered in its final day: the market itself is
# never banned, it is simply judged again when the hold the
# model is actually asking for is under 24 hours. Open trades
# keep the plan they were opened under, always.
BINARY_ENTRY_MAX_SECONDS = 24 * 3600
COIN_SETUP_MOVE_SHARE = 0.75   # PRIOR (ATR is a range, not a
# direction): the edge analyst (edge.py) owns the live share now.
COIN_STOP_ATR = 1.5            # PRIOR: pullback stop, timeframe
# ATRs -- likewise owned and moved by the edge analyst.


def market_shrunk_probability(calibrated, market_price, evidence_n=0,
                              uncertainty=None):
    """Shrink the model toward the market price.

    The audit's 40-60% bucket: model 47.6%, market 43.9%, won
    30.9% -- the price was closer than the model where it trades.
    Less evidence or more uncertainty shrinks more; the gap is
    never taken at face value."""
    if calibrated is None or market_price is None:
        return calibrated, 0.0
    n = max(0, int(evidence_n or 0))
    shrink = 0.35 - 0.20 * n / (n + 100.0)
    shrink += min(0.10, max(0.0, (uncertainty or 0.0) - 0.05))
    shrink = max(0.10, min(0.50, shrink))
    return (round(calibrated - shrink * (calibrated - market_price), 6),
            round(shrink, 4))


def realistic_fill_haircut(spread=None, uncertainty=None,
                           seconds_left=None, timeframe_seconds=None):
    """What the next book is likely to take back, in chance points.

    Real fills moved 5-20 cents in the minute before fill; the
    recheck cancels the worst, so the entry bar charges a declared
    slice of that move up front instead of assuming the judged ask
    is the fill."""
    haircut = 0.005 + min(0.005, abs(spread or 0.0) / 6.0)
    haircut += min(0.004, 0.05 * (uncertainty or 0.0))
    if seconds_left and timeframe_seconds and \
            seconds_left / timeframe_seconds < 0.25:
        haircut += 0.003
    return round(min(0.018, haircut), 6)

SCHEMA = """
CREATE TABLE IF NOT EXISTS dynamic_picks(
 id INTEGER PRIMARY KEY, created REAL, lane TEXT, symbol TEXT,
 rule TEXT, side TEXT, group_key TEXT, state TEXT, price REAL,
 model_prob REAL, calibrated_prob REAL, edge REAL, uncertainty REAL,
 liquidity REAL, dollars REAL DEFAULT 0, contracts REAL DEFAULT 0,
 max_loss REAL DEFAULT 0, expected REAL DEFAULT 0, caps TEXT,
 reason TEXT, numbers TEXT, fill_ts REAL, filled REAL DEFAULT 0,
 avg_price REAL, fee REAL DEFAULT 0, pnl REAL, vault REAL DEFAULT 0,
 external_id INTEGER, plan TEXT, monitor_state TEXT,
 remaining REAL, exit_proceeds REAL DEFAULT 0, exit_fee REAL DEFAULT 0,
 shadow_result TEXT, shadow_pnl REAL, outcome_ts REAL,
 external_kind TEXT, terminal_reason TEXT);
CREATE INDEX IF NOT EXISTS dynamic_picks_state
 ON dynamic_picks(state, created);
CREATE TABLE IF NOT EXISTS dynamic_roles(
 id INTEGER PRIMARY KEY, pick_id INTEGER, seq INTEGER, role TEXT,
 verdict TEXT, reason TEXT, numbers TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS dynamic_roles_pick
 ON dynamic_roles(pick_id, seq);
CREATE INDEX IF NOT EXISTS dynamic_picks_learning
 ON dynamic_picks(lane, rule, created);
CREATE INDEX IF NOT EXISTS dynamic_picks_symbol
 ON dynamic_picks(lane, symbol, state);
"""


def fee_per(price):
    return taker_fee(1000, price) / 1000.0 if price and 0 < price < 1 else 0.0


_UNITS = {"s": 1, "sec": 1, "second": 1, "seconds": 1, "m": 60,
          "min": 60, "minute": 60, "minutes": 60, "h": 3600,
          "hr": 3600, "hour": 3600, "hours": 3600, "d": 86400,
          "day": 86400, "days": 86400, "w": 604800, "week": 604800,
          "weeks": 604800}
_ALIASES = {"hourly": "1h", "daily": "1d", "weekly": "1w",
            "15-minute": "15m", "15 minute": "15m"}


def timeframe_info(value=None, seconds=None):
    """(label, seconds) from a label like '15m'/'1h'/'daily', a
    number of seconds, or a measured duration. An unrecognised
    label is kept as typed, with no invented length."""
    if isinstance(value, (int, float)) and value > 0:
        seconds, value = float(value), None
    if isinstance(value, str) and value.strip():
        text = _ALIASES.get(value.strip().lower(), value.strip().lower())
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[- ]?([a-z]+)s?", text)
        if m and m.group(2) in _UNITS:
            # A measured open-to-close duration wins over a rounded
            # label: Kalshi's 169-hour event is labelled "7 days",
            # and calling it a week would calibrate it against a
            # length it never was.
            if seconds is None:
                seconds = float(m.group(1)) * _UNITS[m.group(2)]
        elif seconds is None:
            return value.strip(), None
    if not seconds or seconds <= 0:
        return None, None
    seconds = float(seconds)
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600),
                       ("m", 60)):
        if seconds % size == 0:
            return "%g%s" % (seconds / size, unit), seconds
    return "%gs" % seconds, seconds


def speed_label(seconds):
    return ("unknown length" if not seconds
            else "fast" if seconds <= 3600 else "longer")


def coin_horizon_plan(timeframe_seconds, atr_pct, cost_fraction,
                      atr_seconds=3600, max_seconds=None,
                      setup_share=None, stop_atr=None):
    """Time, goal and stop for one NEW coin campaign, together.

    The clock is the signal's own, never a 1-2 day default:
    16 bars up to an hour (5m = 80 minutes, 15m = 4 hours,
    1h = 16 hours), 12 bars to 4 hours (4h = 2 days), 10 bars
    to a day (1d = 10 days), 4 bars beyond that (1w = 28 days).
    A typed campaign length can only shorten it, and the move
    is then measured over the shortened clock, not the table's.
    Longer signals may still hold longer; fast ones may not
    borrow a day to make their fees work.

    ``atr_pct`` is the scanner's measured ATR over
    ``atr_seconds`` (hourly in every live caller), scaled by
    square-root time -- the same scaling the old daily-move
    clearance used, now stopped at this trade's own horizon.
    ATR is a range, not a promised direction, so the setup
    move is a declared 75% of that typical move. The profit
    goal is that setup move net of the full cost stack (both
    fees, spread, slippage and margin, compounded by the
    caller), so a goal the horizon cannot pay for is negative
    here and refused by the Strategy gate, never clamped up
    to a 3-9% wish. The drawdown stop is the full cost stack
    plus 1.5 timeframe ATRs: the costs belong in it because a
    fresh position already marks down by about that much, and
    a stop that ignored them would trip on entry. One
    position, no dip lots and no averaging down are the
    campaign engine's shape; goal, drawdown, regime and this
    time limit are its automatic planned sells.
    """
    if not timeframe_seconds or not atr_pct or atr_pct <= 0 \
            or cost_fraction is None or not atr_seconds:
        return None
    tf = float(timeframe_seconds)
    bars = (16 if tf <= 3600 else 12 if tf <= 4 * 3600
            else 10 if tf <= 86400 else 4)
    horizon = bars * tf
    if max_seconds:
        horizon = min(horizon, float(max_seconds))
    if horizon <= 0:
        return None
    costs = float(cost_fraction) * 100.0
    typical = float(atr_pct) * math.sqrt(horizon / float(atr_seconds))
    # The share of the typical move a setup must promise, and the
    # stop's ATR multiple, are learned values owned by the edge
    # analyst (edge.py); the constants are their PRIORS, used when
    # the caller passes nothing.
    share = COIN_SETUP_MOVE_SHARE if setup_share is None \
        else float(setup_share)
    stop = COIN_STOP_ATR if stop_atr is None else float(stop_atr)
    setup = share * typical
    atr_tf = float(atr_pct) * math.sqrt(tf / float(atr_seconds))
    return {"bars": bars, "horizon_seconds": horizon,
            "days": round(horizon / 86400.0, 6),
            "typical_move_pct": round(typical, 6),
            "setup_move_pct": round(setup, 6),
            "cost_pct": round(costs, 6),
            "atr_timeframe_pct": round(atr_tf, 6),
            "goal_pct": round(setup - costs, 6),
            "drawdown_pct": round(costs + stop * atr_tf, 6),
            "setup_move_share": share,
            "stop_atr": stop}


def binary_entry_error(seconds_left):
    """No invented entry window. A binary is judged when it is open
    on fresh data and can execute now; its timeframe, calibration,
    fees, learned bar and Risk decide. Closed/unknown time is handled
    by the caller's real market-open check."""
    return None

def dynamic_edge_bar(uncertainty=None, seconds_left=None,
                     timeframe_seconds=None, volatility=None,
                     spread=None, depth=None):
    """The bar the calibrated edge (fees already taken off) must
    clear, built from what is actually uncertain right now, not a
    fixed rule percent. Capped, so it stays a bar a genuinely good
    price can clear instead of a ban: with the recorded 8-11 percent
    calibration error and about 6-8 percent uncertainty it lands
    near 2-4 percent, and only stacked bad conditions push it up."""
    unc = 0.08 if uncertainty is None else max(0.0, uncertainty)
    parts = {"base": 0.005, "uncertainty": min(0.04, 0.25 * unc),
             "time_left": 0.0, "volatility": 0.0, "spread": 0.0,
             "depth": 0.0}
    if seconds_left is not None and seconds_left > 0:
        if timeframe_seconds:
            left = seconds_left / float(timeframe_seconds)
            parts["time_left"] = 0.01 * max(0.0, 0.25 - left) / 0.25
        elif seconds_left <= 120:
            parts["time_left"] = 0.01
        elif seconds_left <= 300:
            parts["time_left"] = 0.005
        if volatility:
            # Model volatility is per square-root second; this is the
            # move still possible before the close, charged twice.
            parts["volatility"] = min(
                0.012, 2.0 * abs(volatility) * math.sqrt(seconds_left))
    if spread:
        parts["spread"] = min(0.01, 0.10 * abs(spread))
    if depth is not None:
        parts["depth"] = (0.0 if depth >= 200 else
                          0.004 if depth >= 50 else 0.008)
    bar = min(0.06, sum(parts.values()))
    return round(bar, 6), dict(
        {k: round(v, 6) for k, v in parts.items()}, cap=0.06,
        fees="already taken off the edge before this bar")


def _clamp(value, low=0.0, high=1.0):
    return max(low, min(high, float(value)))


# What each timing-risk part is called in the plain reason a pick
# carries on its own record.
_TIMING_DRIVERS = {
    "volatility": "the price is moving fast",
    "distance": "spot is close to the target",
    "spread": "the buy/sell gap is wide",
    "depth": "the book is thin",
    "accuracy": "accuracy is shaky",
    "fees": "fees eat a lot of this price",
    "learning": "similar past picks lost",
    "pace": "checks are slow for this market length",
    "drift": "check timing drifts"}


def dynamic_timing(c):
    """This pick's condition size and pause numbers; no entry cutoff.

    No fixed cutoff and no fixed size for all picks (you,
    2026-12-15, after pick 44 entered with 68 seconds left and
    filled with about 11). The floor is physical, not a rule
    minute: one real check must still be able to fill it, later
    checks must be able to monitor it, and the last of those must
    land with time to get out -- at the cadence and drift checks
    for this market really run at. How many monitor checks, how
    much margin, how small, and how tight the stop are then this
    pick's own: timeframe, time left, volatility, distance to
    target, spread and depth, fees, accuracy and past similar
    losses. A calm, deep, fast-checked pick may enter later and
    larger; a volatile, thin, slow-checked one stops earlier and
    smaller. Every number and the plain reason are persisted with
    the pick, and the fill recheck recomputes them fresh.
    """
    left = c.get("seconds_left")
    tf = float(c.get("timeframe_seconds") or left or 900)
    cadence = _clamp(c.get("poll_cadence_seconds") or POLL_SECONDS,
                     5.0, 3600.0)
    # Cadence poisoning (audit): after a pause a 900-second market
    # "needed" 1,513-1,739 seconds and banned itself. A check pace
    # slower than half the market is a pause, not a cadence, and no
    # required entry below may exceed the timeframe itself.
    cadence = min(cadence, max(20.0, tf / 2.0))
    drift = c.get("poll_drift_seconds")
    drift = (max(5.0, 0.25 * cadence) if drift is None
             else _clamp(drift, 0.0, max(30.0, cadence)))
    step = cadence + drift      # one real check wait, drift included
    vol, spot, target = (c.get("volatility"), c.get("spot"),
                         c.get("target"))
    spread = abs(c["spread"]) if c.get("spread") is not None else 0.05
    depth = c.get("liquidity")
    depth = c.get("ask_depth_total") or 0.0 if depth is None else depth
    uncertainty = 0.08 if c.get("uncertainty") is None \
        else c["uncertainty"]
    evidence = max(0, int(c.get("evidence_n") or 0))
    price = c.get("price")
    fee = fee_per(price) if price and 0 < price < 1 else 0.0
    edge = abs(c.get("calibrated_edge") or c.get("edge") or 0.0)
    z = None
    if spot and target and vol and left and left > 0:
        # How many expected moves spot sits from the target: on the
        # target is a coin flip, several moves away is clearer.
        z = abs(math.log(spot / target)) / (abs(vol) * math.sqrt(left))
        distance = 1.0 / (1.0 + z)
    elif spot and target:
        distance = _clamp(1.0 - abs(spot / target - 1.0) / 0.005)
    else:
        z, distance = None, 0.5     # unknown is neutral, never calm
    parts = {
        "volatility": _clamp(abs(vol) * math.sqrt(step) / 0.0015)
        if vol else 0.5,
        "distance": distance,
        "spread": _clamp(spread / 0.15),
        "depth": 1.0 if depth <= 0 else
        _clamp(1.0 - math.log10(depth + 1.0) / 3.0),
        "accuracy": _clamp(0.65 * _clamp(uncertainty / 0.12)
                           + 0.35 * (1.0 - evidence / (evidence + 50.0))
                           + abs(c.get("calibration_error") or 0.0)),
        "fees": _clamp(0.5 * (fee / price) / 0.08
                       + 0.5 * fee / (edge + fee + 0.02))
        if fee and price else 0.5,
        "learning": _clamp((1.0 - c.get("learning_factor", 1.0)) / 0.75
                           + 0.5 * (c.get("learning_extra_edge") or 0.0)
                           / 0.05),
        "pace": _clamp(step / tf / 0.35) if tf else 0.5,
        "drift": _clamp(drift / cadence / 0.5)}
    weights = {"volatility": 0.18, "distance": 0.14, "spread": 0.12,
               "depth": 0.14, "accuracy": 0.14, "fees": 0.06,
               "learning": 0.10, "pace": 0.08, "drift": 0.04}
    risk = sum(weights[k] * v for k, v in parts.items())
    # Calm needs one monitor check after the fill; stacked risk
    # needs up to about two and a half, plus a bigger margin at the
    # last check. Longer markets add a little, well under their
    # length (square root, never a fixed slice of a day or week).
    # Graded taken and skipped picks move the checks themselves:
    # late losses demand more watching and margin next time, a
    # skipped record that would have won eases it a little.
    learned = _clamp(c.get("learning_timing_factor") or 1.0, 0.9, 1.6)
    # Joshua, 2026-12-17: no invented "needs 256 seconds" obstacle.
    # A market that is open, on a fresh book/price, clearing fees,
    # its learned bar and Risk, and executable now, is either a good
    # buy or it is not. Poll cadence/monitor counts never ban or
    # zero it; settlement is automatic even if no later poll lands.
    # Pick 44's protection is the fresh fill recheck, not minutes.
    monitors = margin = fill_required = required = 0.0
    headroom = (left / tf if left and tf else 0.0)
    time_factor = 1.0 if left and left > 0 else 0.0
    condition = 1.0 - 0.20 * risk
    drivers = [k for k, v in sorted(parts.items(),
                                    key=lambda x: -weights[x[0]] * x[1])
               if parts[k] >= 0.45][:3]
    why = ("No invented minutes: this market is open with %s seconds "
           "left, so it is judged now on a fresh book and price, fees, "
           "its learned bar and Risk, and whether it can execute now. "
           "Conditions size it at %.0f%%.%s"
           % ("unknown" if left is None else "%.0f" % left,
              time_factor * condition * 100,
              " Smaller because "
              + ", ".join(_TIMING_DRIVERS[k] for k in drivers) + "."
              if drivers else ""))
    return {
        "latest_safe_entry_seconds": round(required, 1),
        "fill_required_seconds": round(fill_required, 1),
        "seconds_left": left, "timeframe_seconds": tf,
        "poll_cadence_seconds": round(cadence, 1),
        "poll_drift_seconds": round(drift, 1),
        "poll_cadence_source": c.get("poll_cadence_source")
        or "default check pace",
        "check_step_seconds": round(step, 1),
        "learning_timing_factor": round(learned, 4),
        "monitor_checks": round(monitors, 2),
        "exit_margin_seconds": round(margin, 1),
        # The time-exit threshold is about a check wide, so a real
        # poll lands inside it; rougher picks start out sooner.
        # No invented time exit either: own stop/profit/settlement.
        "exit_seconds_left": 0.0,
        "pause_age_seconds": round(_clamp(30.0 + 0.5 * step, 45.0,
                                          DATA_MAX_AGE), 1),
        "pause_apart_seconds": round(_clamp(10.0 + 0.25 * step, 15.0,
                                            DATA_MAX_APART), 1),
        # How far the ask may move before the fill is a different
        # deal than the one judged: calm picks get the full room.
        "price_tolerance": round(0.03 + 0.02 * (1.0 - risk), 4),
        "price_tolerance_pct": round(25.0 + 15.0 * (1.0 - risk), 1),
        "risk": round(risk, 4),
        "risk_parts": {k: round(v, 3) for k, v in parts.items()},
        "distance_z": None if z is None else round(z, 3),
        "headroom": round(headroom, 3),
        "time_left_fraction": round(headroom, 3),
        "time_factor": round(time_factor, 4),
        "condition_factor": round(condition, 4),
        "size_factor": round(time_factor * condition, 4),
        "reason": why}


def _numbers(row):
    try:
        out = json.loads((row or {}).get("numbers") or "{}")
    except Exception:
        return {}
    return out if isinstance(out, dict) else {}


def _row_timeframe(row):
    numbers = _numbers(row)
    if numbers.get("timeframe"):
        return numbers["timeframe"]
    # Picks saved before timeframes existed were all the one
    # 15-minute market, and say so in their own numbers.
    return "15m" if "15-MINUTE" in str(numbers.get("market_state") or "") \
        else None


def kelly_dollars(c, allowance, fraction=None):
    """Best estimated size under caps, never a certainty.

    Binary picks: fractional Kelly on a conservative probability.
    The fraction comes from the sizing governor (governor.py):
    0.10 of full Kelly while a lane's calibrated chances are
    unproven against the market price, rising to 0.25 as its
    graded record earns it -- and only ever on the calibrated
    chance, never the raw model number.  KELLY_FRACTION below is
    only the fallback for callers that have no farm to govern
    with (offline tests); every live path passes the governor's
    fraction in.  Evidence moves size once, in the allocator, not
    again here. The uncertainty haircut here is a quarter of the
    uncertainty, not all of it: the dynamic bar already charged
    uncertainty before the pick got this far, and calibration
    already corrected the measured error, so subtracting the
    whole uncertainty again counted it three times and sized
    every compatible trade at $0. Coin campaigns never come here:
    a cycle clearance is not a binary probability, and
    coin_campaign_dollars sizes them. $0 when edge or accuracy
    does not justify size.
    """
    fraction = KELLY_FRACTION if fraction is None else fraction
    n = max(0, int(c.get("evidence_n") or 0))
    shrink = n / (n + 50.0) if n else 0.15
    if c.get("calibrated_prob") is not None and c.get("price"):
        cost = c["price"] + fee_per(c["price"])
        if not 0 < cost < 1:
            return 0.0, {"shrink": shrink, "kelly": 0.0}
        haircut = 0.0 if c.get("p_used") is not None else \
            0.25 * (c.get("uncertainty") or 0.0)
        p = max(0.0, min(1.0, (c.get("p_used")
                               or c["calibrated_prob"]) - haircut))
        b = (1.0 - cost) / cost
        f = (b * p - (1.0 - p)) / b if b else 0.0
        raw = allowance * max(0.0, f) * fraction
        return raw, {"conservative_prob": round(p, 4),
                     "uncertainty_haircut": round(haircut, 4),
                     "kelly": round(max(0.0, f), 4),
                     "fraction": fraction, "shrink": round(shrink, 3),
                     "cost_per_contract": round(cost, 4)}
    edge, down = c.get("edge") or 0.0, max(c.get("downside") or 0.06, 1e-6)
    raw = allowance * max(0.0, edge / down) * fraction
    return raw, {"edge_over_downside": round(edge / down, 4),
                 "fraction": fraction, "shrink": round(shrink, 3)}


def _allocate_kalshi_sized(cands, limits, gov, farm, now=None):
    """Kalshi binary sizing from the sizing worker (sizing.py).

    The worker is the one sizing authority for binary picks: it
    sizes each pick from its family's own measured record -- the
    settled picks saved under the pick's rule -- shrunk by that
    record's own sample size and spread, against the Kalshi
    platform's own cash.  The old stack for this path is gone,
    not layered underneath: no Kelly fraction from the governor
    or the allocation analyst, no learned per-trade bound
    (allocation.bound_for), no learned group bound, no
    shared-bet shrink.  That is the governor principle in
    allocation.py's voice: the worker that measured the record
    decides the size, and a fixed factor or a second bound
    stacked on top is how one pick once took a whole platform
    while the rest shrank to pennies.  What stays is not
    sizing: the governor's blocked verdict (a protection --
    cooldown / lockout), the real book's depth as a physical
    bound, whole contracts only, and at least a cent of
    expected value after exact fees.  Platform cash is tracked
    down as the batch's sized picks land, strongest expected
    return per dollar first.  A family whose record earns no
    size is refused with the worker's own numbers, through the
    chain's normal refusal recording.  Coin campaigns never
    come here: _allocate_coins sizes them, unchanged."""
    from . import money as _money
    from . import sizing as _sizing
    allowance = float(limits["allowance"])
    remaining = _money.cash_available(farm.db, "kalshi")
    prepared = []
    for c in cands:
        p = c.get("p_used")
        if p is None and c.get("calibrated_prob") is not None \
                and c.get("price"):
            p, weight = ev_mod.p_used(
                c["calibrated_prob"], c["price"],
                c.get("evidence_class"), c.get("evidence_n") or 0)
            c = dict(c, p_used=p, model_weight=weight)
        timing = c.get("dynamic_timing")
        if timing is None and c.get("lane") == "kalshi" \
                and c.get("seconds_left") is not None:
            timing = dynamic_timing(c)
            c = dict(c, dynamic_timing=timing)
        prepared.append(c)

    def strength(c):
        if c.get("calibrated_prob") is not None and c.get("price"):
            cost = c["price"] + fee_per(c["price"])
            return ((c.get("p_used") or c["calibrated_prob"]) - cost) \
                / cost if cost else 0.0
        return c.get("edge") or 0.0

    out = []
    for c in sorted(prepared, key=lambda r: -strength(r)):
        caps, dollars, contracts, expected = [], 0.0, 0.0, 0.0
        how = {"p_used": c.get("p_used"),
               "learning_factor": c.get("learning_factor", 1.0),
               "evidence_class": c.get("evidence_class"),
               "own_settings_basis": "this pick's chance, price, "
               "exact fee, book, time, evidence and learning records"}
        if c.get("dynamic_timing"):
            how.update(timing_factor=c["dynamic_timing"]["size_factor"],
                       time_factor=c["dynamic_timing"]["time_factor"],
                       condition_factor=c["dynamic_timing"]
                       ["condition_factor"],
                       latest_safe_entry_seconds=c["dynamic_timing"]
                       ["latest_safe_entry_seconds"])
        g = (gov or {}).get(c.get("lane") or "kalshi")
        if g:
            how["governor"] = {
                "fraction": g["fraction"],
                "multiplier": g["multiplier"],
                "blocked": bool(g["blocked"]),
                "skill": g.get("skill"),
                "samples": g.get("samples"),
                "drawdown": g.get("drawdown"),
                "reason": g.get("reason")}
        price = c.get("price")
        p = c.get("p_used")
        if p is None:
            p = c.get("calibrated_prob")
        if g and g["blocked"]:
            how["refusal"] = ("$0: the sizing governor has this "
                              "lane paused -- %s"
                              % (g.get("reason") or "protection"))
        elif remaining is None:
            how["refusal"] = ("$0: the Kalshi platform account is "
                              "not started, so no size.")
        elif not price or p is None:
            how["refusal"] = ("$0: no executable price or no "
                              "calibrated chance, so the sizing "
                              "worker has nothing to size.")
        else:
            sized = _sizing.size_for(
                farm, lane="kalshi",
                family=c.get("rule") or MAIN_RULE,
                prob=p, price=price,
                fee_per_unit=_money.kalshi_taker_fee(1, price),
                platform_cash=remaining, min_qty=1, now=now)
            how["sizing"] = sized
            if not sized.get("sized"):
                how["refusal"] = "$0: " + (
                    sized.get("reason")
                    or "the sizing worker stood this family down "
                    "on its measured record")
            else:
                contracts = float(int(sized.get("qty") or 0))
                unit_cost = float(sized.get("unit_cost")
                                  or (price + fee_per(price)))
                if c.get("liquidity") is not None and unit_cost:
                    # The real book's depth is a physical bound,
                    # not a sizing opinion: never more contracts
                    # than the book actually offers at passing
                    # prices.
                    depth_contracts = int(
                        float(c["liquidity"]) / unit_cost)
                    if contracts > depth_contracts:
                        contracts = float(depth_contracts)
                        caps.append("real book depth")
                if contracts < 1:
                    how["refusal"] = (
                        "$0: the real book's depth holds no whole "
                        "contract at the sized price. It stays "
                        "cash.")
                    contracts = 0.0
                else:
                    dollars = round(contracts * unit_cost, 2)
                    expected = round(
                        contracts * (p - unit_cost
                                     - (c.get("fill_haircut")
                                        or 0.0)), 4)
                    if not ev_mod.worth_trading(expected):
                        dollars, contracts = 0.0, 0.0
                        how["refusal"] = (
                            "$0: the whole claimed expected value "
                            "is under a cent after exact fees -- "
                            "activity, not a test.")
                    else:
                        remaining = round(
                            max(0.0, remaining - dollars), 6)
                        if caps:
                            how["sizing"] = dict(
                                sized, qty=int(contracts),
                                dollars=dollars)
        how["why_plain"] = how.get("refusal") or (
            "Kalshi balance $%.0f. Sized by the sizing worker "
            "from the %s family's own measured record. Limited "
            "by %s."
            % ((how.get("sizing") or {}).get("platform_cash")
               or allowance,
               c.get("rule") or MAIN_RULE,
               ", ".join(caps) if caps else
               "the family record and Kalshi's own cash"))
        out.append(dict(c, dollars=dollars, contracts=contracts,
                        max_loss=dollars,
                        expected=expected, caps=caps, sizing=how))
    return out


def _allocate_proportional(cands, limits, room, groups, gov=None,
                           alloc=None, farm=None, now=None):
    """Binary picks: fractional Kelly on the conservative chance
    under the sizing governor (governor.py), capped by the
    governor's per-trade cap, real book depth and actual cash --
    no compounding multiplier stack.  The old stack (half Kelly x
    a proof factor x a learning factor x a timing factor, each
    shrinking the last, down to $0.45 picks and a scale-up path
    that could never fire) is replaced: the governor's fraction
    (0.10 unproven, up to 0.25 earned) is the only Kelly
    fraction, its drawdown multiplier is the only lane-level
    shrink, and learning now acts where it belongs -- in the
    calibrated chance itself and in the governor's skill and
    lockout maths.  Per-pick timing still shapes the pick's own
    plan and entry, never its dollars.  A passing pick is never
    floored up; the venue minimum and at least a cent of expected
    value after exact fees are the only dollar tests.  Strongest
    expected return per dollar funds first, so a crowded batch
    never scales everybody down to dust.

    v2.4.0 (Joshua's order): when ``alloc`` is given (the live
    path), every pick is sized against ITS OWN PLATFORM's
    account and learned allocation parameters (allocation.py):
    the Kelly bankroll is the platform's own balance, the
    fraction is the platform's learned Kelly fraction, and the
    per-trade / event-group bounds are the platform's learned
    bounds -- never below the trade's own minimum viable size,
    so a small account sizes by its fee math, not by a fixed
    percent of the whole pot. Without ``alloc`` (offline tests)
    the starting priors stand in, applied to the one allowance
    exactly as the old constants did."""
    if farm is not None:
        # The live path: Kalshi binary picks are sized by the
        # sizing worker (sizing.py) from their family's measured
        # record -- see _allocate_kalshi_sized.  The math below
        # (governor/allocation Kelly and bounds) remains only
        # for callers with no farm (offline tests) and for any
        # non-Kalshi binary candidate, of which the chain
        # currently produces none; coin campaigns are split out
        # by allocate() before this function is ever called.
        kalshi = [c for c in cands
                  if (c.get("lane") or "kalshi") == "kalshi"]
        rest = [c for c in cands
                if (c.get("lane") or "kalshi") != "kalshi"]
        out = _allocate_kalshi_sized(kalshi, limits, gov, farm,
                                     now) if kalshi else []
        if rest:
            out += _allocate_proportional(rest, limits, room,
                                          groups, gov=gov,
                                          alloc=alloc)
        return out
    from . import governor as _gov
    from . import allocation as _alloc
    from .money import platform_of_lane as _platform_of
    allowance = float(limits["allowance"])
    sized = []
    for c in cands:
        p = c.get("p_used")
        if p is None and c.get("calibrated_prob") is not None \
                and c.get("price"):
            p, weight = ev_mod.p_used(
                c["calibrated_prob"], c["price"],
                c.get("evidence_class"), c.get("evidence_n") or 0)
            c = dict(c, p_used=p, model_weight=weight)
        timing = c.get("dynamic_timing")
        if timing is None and c.get("lane") == "kalshi" \
                and c.get("seconds_left") is not None:
            timing = dynamic_timing(c)
            c = dict(c, dynamic_timing=timing)
        lane = c.get("lane") or "kalshi"
        platform = _platform_of(lane) or lane
        actx = (alloc or {}).get(platform)
        g = (gov or {}).get(lane)
        if actx:
            fraction = float(actx["params"]["kelly_fraction"])
            base = float(actx["worth"])
        else:
            fraction = g["fraction"] if g else _gov.FRACTION_FLOOR
            base = allowance
        # Every binary, proven or not: fractional Kelly on THIS
        # pick's calibrated chance after its exact fee, against
        # its own platform's balance when accounts are live.
        raw, how = kelly_dollars(c, base, fraction=fraction)
        learning = c.get("learning_factor", 1.0)
        how.update(p_used=p, learning_factor=learning,
                   evidence_class=c.get("evidence_class"),
                   own_settings_basis="this pick's chance, price, exact fee, book, time, evidence and learning records")
        if timing:
            how.update(timing_factor=timing["size_factor"],
                       time_factor=timing["time_factor"],
                       condition_factor=timing["condition_factor"],
                       latest_safe_entry_seconds=
                       timing["latest_safe_entry_seconds"])
        if g:
            how["governor"] = {
                "fraction": g["fraction"],
                "multiplier": g["multiplier"],
                "blocked": bool(g["blocked"]),
                "skill": g.get("skill"),
                "samples": g.get("samples"),
                "drawdown": g.get("drawdown"),
                "reason": g.get("reason")}
            if g["blocked"]:
                raw = 0.0
                how["refusal"] = ("$0: the sizing governor has this "
                                  "lane paused -- %s"
                                  % (g.get("reason") or "protection"))
            else:
                raw *= float(g["multiplier"])
        caps, dollars = [], raw
        min_viable = _alloc.minimum_viable_size(
            lane, c.get("price"), c.get("min_order_size"))
        how["minimum_viable"] = min_viable
        how["bankroll"] = base
        if actx:
            bound, which = _alloc.bound_for(
                actx["params"], actx["worth"], min_viable,
                actx["cash"])
            how["allocation"] = {
                "platform": platform,
                "kelly_fraction": float(
                    actx["params"]["kelly_fraction"]),
                "max_risk_fraction": float(
                    actx["params"]["max_risk_fraction"]),
                "group_fraction": float(
                    actx["params"]["group_fraction"]),
                "params_version": actx["params"].get("version"),
                "platform_worth": round(float(actx["worth"]), 4),
                "bound": bound, "bound_kind": which,
                "minimum_viable": min_viable}
            if dollars > bound:
                dollars = bound
                if which == "fee minimum":
                    caps.append(
                        "the smallest size whose fees stop "
                        "dominating this trade ($%.2f) -- the "
                        "learned bound is smaller, so the fee "
                        "math sets the size" % min_viable)
                elif which == "platform cash":
                    caps.append("%s's own free cash ($%.2f)"
                                % (platform.capitalize(), bound))
                else:
                    caps.append(
                        "learned per-trade bound for %s (%.1f%% "
                        "of its own $%.2f balance, set by its "
                        "allocation record)"
                        % (platform.capitalize(),
                           100 * float(
                               actx["params"]["max_risk_fraction"]),
                           float(actx["worth"])))
        else:
            per_trade_cap = _alloc.PRIOR_MAX_RISK_FRACTION \
                * allowance
            if dollars > per_trade_cap:
                dollars = per_trade_cap
                caps.append("per-trade bound (the starting "
                            "prior: 5% of the allowance, until "
                            "the platform's allocation record "
                            "sets its own)")
        if c.get("calibrated_prob") is not None and c.get("price"):
            # A binary can lose its WHOLE stake before any check
            # sees a stop, so Kelly sizes the stake itself and the
            # shown per-trade cap is the full-stake cap. The old
            # hidden 3%-of-allowance binary budget is gone.
            how["full_stake_loss_sizing"] = (
                "binary half Kelly already assumes the WHOLE stake "
                "can be lost; actual cash, this book and competing "
                "picks bind, never a global per-trade setting")
            cost0 = c["price"] + fee_per(c["price"])
            _pp = c.get("p_used") or c["calibrated_prob"]
            how["expected_over_stake"] = round(
                (_pp - cost0) / cost0 if cost0 else 0, 4)
        for name, cap in ((c.get("liquidity_cap_name") or "real book depth",
                           c.get("liquidity")),):
            if cap is not None and dollars > cap:
                dollars, _ = float(cap), caps.append(name)
        sized.append([c, max(0.0, dollars), caps, how])

    def strength(row):
        c = row[0]
        if c.get("calibrated_prob") is not None and c.get("price"):
            cost = c["price"] + fee_per(c["price"])
            return ((c.get("p_used") or c["calibrated_prob"]) - cost) / cost if cost else 0.0
        return c.get("edge") or 0.0

    groups = dict(groups)
    left = max(0.0, float(room))
    lefts = {}
    if alloc:
        for p, ctx in alloc.items():
            lefts[p] = max(0.0, float(ctx.get("cash") or 0.0))
    for row in sorted(sized, key=lambda r: -strength(r)):
        c, dollars, caps, how = row
        if not dollars:
            continue
        group = c.get("group_key") or c.get("symbol")
        already = max(0.0, groups.get(group, 0.0))
        if already and dollars:
            # Same shared bet already has money in it: this pick
            # shrinks in proportion to that actual context. No
            # fixed correlation dollars or percent.
            factor = dollars / (dollars + already)
            dollars *= factor
            how["shared_bet_context"] = {"already_in": round(already,4),
                                          "factor": round(factor,4)}
            caps.append("money already on the same shared bet")
        # Worst-case bound for one event group: with per-platform
        # accounts it is the platform's LEARNED group bound over
        # its own balance (allocation.py; the old fixed 10% of
        # the whole allowance survives only as the starting
        # prior on the offline path). Account protection on
        # correlated outcomes, learned per platform.
        platform = _platform_of(c.get("lane") or "kalshi") \
            or (c.get("lane") or "kalshi")
        actx = (alloc or {}).get(platform)
        if actx:
            group_room = _alloc.group_bound_for(
                actx["params"], actx["worth"], already)
            if dollars > group_room:
                dollars = max(0.0, group_room)
                caps.append(
                    "learned event-group bound for %s (%.1f%% of "
                    "its own $%.2f balance, set by its allocation "
                    "record)" % (platform.capitalize(),
                                 100 * float(actx["params"]
                                             ["group_fraction"]),
                                 float(actx["worth"])))
            plat_left = lefts.get(platform, 0.0)
            if dollars > plat_left:
                dollars = plat_left
                caps.append("%s's own cash left"
                            % platform.capitalize())
        else:
            group_room = _alloc.PRIOR_GROUP_FRACTION * allowance \
                - already
            if dollars > group_room:
                dollars = max(0.0, group_room)
                caps.append("event-group bound (the starting "
                            "prior: 10% of the allowance, until "
                            "the platform's allocation record "
                            "sets its own)")
            if dollars > left:
                dollars = left
                if "actual cash left" not in caps:
                    caps.append("actual cash left")
        if dollars <= 0:
            how["refusal"] = ("$0: nothing fits %s. The cash stays "
                              "free." % (", ".join(caps) or "the caps"))
            row[1] = 0.0
            continue
        row[1] = dollars
        groups[group] = groups.get(group, 0.0) + dollars
        left -= dollars
        if platform in lefts:
            lefts[platform] = max(0.0, lefts[platform] - dollars)
    out = []
    for c, dollars, caps, how in sized:
        dollars = math.floor(max(0.0, dollars) * 100) / 100.0
        cost = (c["price"] + fee_per(c["price"])) \
            if c.get("calibrated_prob") is not None and c.get("price") else None
        contracts = float(int(dollars / cost + 1e-9)) if cost else 0.0
        if cost:
            # Whole real tickets only; the leftover stays cash.
            dollars = round(contracts * cost, 2)
            if not contracts:
                dollars = 0.0
        _p = c.get("p_used")
        if _p is None:
            _p = c.get("calibrated_prob")
        expected = round(contracts * (_p - cost
                                      - (c.get("fill_haircut") or 0.0)), 4) \
            if cost and _p is not None else \
            round(dollars * (c.get("edge") or 0.0), 4)
        if cost and contracts and not ev_mod.worth_trading(expected):
            dollars, contracts, expected = 0.0, 0.0, expected
            how["refusal"] = ("$0: the whole claimed expected value "
                              "is under a cent after exact fees -- "
                              "activity, not a test.")
        if dollars and how.get("minimum_viable") \
                and dollars + (cost or 0.0) \
                < how["minimum_viable"] - 0.005:
            # No crumbs: what survived the bounds is under the
            # smallest size this trade's own fee math can carry.
            # Named plainly, with both numbers.
            how["refusal"] = (
                "$0: only $%.2f could be sized here, under the "
                "$%.2f minimum this trade's own fees and contract "
                "size require -- a smaller trade would be fees "
                "and granularity, not the pick. It stays cash."
                % (dollars, how["minimum_viable"]))
            dollars, contracts = 0.0, 0.0
        if cost and contracts:
            how["ev"] = ev_mod.ev_range(
                _p, c.get("calibrated_prob"), c["price"],
                [(c["price"], contracts)],
                lambda q, pr: q * fee_per(pr),
                haircut=c.get("fill_haircut") or 0.0,
                weight=c.get("model_weight"),
                basis="settlement; planned early sell pays spread "
                      "+ second fee, exit reserve charged in gate")
            how["ev"]["size_reason"] = {
                k: how.get(k) for k in ("kelly", "conservative_prob",
                                        "timing_factor", "learning_factor",
                                        "shared_bet_context", "governor")}
            how["ev"]["size_reason"]["caps_hit"] = caps
            how["ev"]["evidence_class"] = c.get("evidence_class")
        how["why_plain"] = how.get("refusal") or (
            "%s $%.0f. %s Limited by %s. Not bigger: %s. "
            "Not smaller: it passed every gate after fees, so it "
            "gets real size, not a token lot."
            % ("Platform balance" if how.get("allocation")
               else "Allowance",
               how.get("bankroll", allowance),
               how.get("full_stake_loss_sizing") or "Risk-sized.",
               ", ".join(caps) if caps else "its own risk size",
               "full-stake loss, real depth, shared-bet money and actual cash"
               if cost else "its own risk and actual cash"))
        out.append(dict(c, dollars=dollars, contracts=contracts,
                        max_loss=dollars if cost else
                        round(dollars * (c.get("downside") or 1.0), 2),
                        expected=expected, caps=caps, sizing=how))
    return out


def coin_campaign_dollars(c, limits):
    """Campaign capital for one coin, before the batch caps.

    Not Kelly, and not an expected return. A grid's spacing minus
    its costs is the clearance on one completed cycle; how many
    cycles complete, and whether the coin walks away instead, is
    not measured, so no probability or profit is invented from
    it. The old formula treated that clearance as a binary bet's
    edge -- allowance x clearance/drawdown x quarter Kelly x a
    no-evidence shrink -- which priced a $250 typed campaign at
    $0.63-$12.24 on the real record and then refused every one.

    A campaign is capital with its own drawdown stop, and the
    engine already volatility-targets how much of it is deployed.
    So size starts from the typed money for one coin (the typed
    per-trade cap where no campaign money is typed yet) and is
    scaled by what was actually measured: cost clearance, traded
    volume, the regime reading (mean-reversion half-life for a
    grid, trend chance for a pullback), spread and state chance,
    shrunk for a short candle record and by a losing saved
    backtest where one exists. These weights are a declared
    sizing heuristic, not a claim of an optimal or profitable
    size; the typed caps and the engine's viable minimum decide
    what can really run.
    """
    edge = c.get("edge") or 0.0
    if edge <= 0:
        return 0.0, {"quality": 0.0, "cost_clearance": round(edge, 6)}
    costs = c.get("cost_fraction") or 0.0
    # Full marks when the clearance beyond both fees, spread,
    # slippage and the typed margin is 40% of those costs again.
    clearance = _clamp(edge / costs / 0.40) if costs else 0.0
    volume = c.get("volume_usd")
    if volume is None and c.get("liquidity") is not None:
        volume = c["liquidity"] * 1000.0   # the 0.1% allowance, undone
    liquidity = (_clamp(math.log10(volume / 1_000_000) / 3.0)
                 if volume and volume > 1_000_000 else 0.0)
    prob = c.get("state_probability")
    prob = 0.5 if prob is None else _clamp(prob)
    half_life = c.get("ou_half_life_hours")
    if c.get("strategy") == "TREND_PULLBACK":
        regime = prob
    elif half_life:
        # The scanner already refuses a range whose measured
        # half-life is over 72 hours; faster reversion sizes up.
        regime = _clamp(1.0 - half_life / 72.0)
    else:
        regime = 0.5          # no reading is neutral, never good
    spread = _clamp(1.0 - (c.get("spread") or 0.0) / 0.005)
    quality = (0.35 * clearance + 0.25 * liquidity + 0.15 * regime
               + 0.10 * spread + 0.15 * prob)
    n = max(0, int(c.get("evidence_n") or 0))
    shrink = 0.5 + 0.5 * n / (n + 50.0) if n else 0.5
    # This coin only: measured quality (cubed, so weak coins fall
    # away fast), evidence, its drawdown and cost clearance against
    # the actual account. Actual cash/competing picks bind later.
    backtest = c.get("backtest_factor")
    backtest = 1.0 if backtest is None else backtest
    downside = max(0.005, float(c.get("downside") or 0.06))
    clearance_share = edge / (edge + costs) if edge + costs else 0.0
    account = float(limits.get("account_worth") or limits["allowance"])
    raw = (account * quality ** 3 * shrink * backtest
           * (0.55 + clearance_share) / (1.0 + 4.0 * downside))
    return raw, {"quality": round(quality, 4),
                 "quality_parts": {"cost_clearance": round(clearance, 3),
                                   "volume": round(liquidity, 3),
                                   "regime": round(regime, 3),
                                   "spread": round(spread, 3),
                                   "state": round(prob, 3)},
                 "cost_clearance": round(edge, 6),
                 "cost_fraction": round(costs, 6) if costs else None,
                 "evidence_candles": n,
                 "uncertainty_shrink": round(shrink, 3),
                 "backtest_factor": backtest,
                 "account_worth": account, "downside": downside,
                 "clearance_share": round(clearance_share,4),
                 "own_settings_basis": "this coin quality, volume, regime, spread, drawdown, fees, evidence and learning",
                 "expected_profit": "not estimated: completed cycles "
                 "are not known, so none is claimed"}


def _coin_result(c, dollars, caps, how):
    dollars = math.floor(max(0.0, dollars) * 100 + 1e-9) / 100.0
    how["why_plain"] = (
        "Quality %.0f/100 from clearance, volume, regime, spread "
        "and record; $%.2f campaign, about $%.2f able to be bought "
        "and the rest reserve. Limited by %s. Not bigger: "
        "volatility, correlation and confidence. Not smaller: it "
        "passed every gate after all fees, so it deploys real "
        "money, not a $10 token lot."
        % ((how.get("quality") or 0) * 100, dollars,
           dollars * (c.get("deploy_fraction") or 0),
           ", ".join(caps) if caps else "its own quality size"))
    return dict(c, dollars=dollars, contracts=0.0,
                max_loss=round(dollars * (c.get("downside") or 1.0), 2),
                expected=0.0, caps=caps, sizing=how)


def _allocate_coins(coins, limits, room, groups, gov=None,
                    alloc=None):
    """Fund whole campaigns, strongest first, or leave the cash.

    Every coin is one shared bet, so scaling a batch of nine down
    in proportion to a $75 shared cap leaves nine campaigns too
    small for the engine to buy a single lot -- the second half
    of the zero-campaign bug, hidden behind the first. Instead
    each coin's desired size is bound by the per-trade cap, the
    typed campaign money and its volume allowance; coins are
    ranked on the measured quality above; a coin joins only if
    its own viable minimum still fits the shared-bet, exposure,
    cash and free spot money; and what is left over the minimums
    is shared in proportion to the headroom each coin earned.
    Nothing is thinned below what the engine can run, nothing is
    inflated to make a trade happen, and unspent room stays cash.

    v2.4.0: with per-platform accounts (``alloc``), the room is
    the COINS account's own cash, the account worth behind the
    quality sizing is the coins account's own balance, and each
    campaign is also bound by the coins platform's learned
    per-trade bound (allocation.py)."""
    from . import allocation as _alloc
    actx = (alloc or {}).get("coins")
    rows = []
    g = (gov or {}).get("coins")
    for c in coins:
        raw, how = coin_campaign_dollars(c, limits)
        # The governor's drawdown multiplier replaces the old
        # lane-level learning shrink here too (the two measured
        # the same finished record; stacking them double-counted
        # it).  Learning still acts per campaign through the
        # campaign's own record and the governor's skill maths.
        how["learning_factor"] = c.get("learning_factor", 1.0)
        if g:
            how["governor"] = {
                "multiplier": g["multiplier"],
                "blocked": bool(g["blocked"]),
                "skill": g.get("skill"),
                "drawdown": g.get("drawdown"),
                "reason": g.get("reason")}
            if g["blocked"]:
                raw = 0.0
                how["governor_blocked"] = (
                    "the sizing governor has this lane paused -- %s"
                    % (g.get("reason") or "protection"))
            else:
                raw *= float(g["multiplier"])
        raw *= c.get("proof_size_factor", 1.0)
        how["proof_size_factor"] = c.get("proof_size_factor", 1.0)
        how["evidence_class"] = c.get("evidence_class")
        desired, caps = raw, []
        if actx:
            bound, which = _alloc.campaign_bound_for(
                actx["params"], actx["worth"],
                float(c.get("viable_minimum") or 0.0), actx["cash"])
            how["allocation"] = {
                "platform": "coins",
                "max_risk_fraction": float(
                    actx["params"]["max_risk_fraction"]),
                "group_fraction": float(
                    actx["params"]["group_fraction"]),
                "params_version": actx["params"].get("version"),
                "platform_worth": round(float(actx["worth"]), 4),
                "bound": bound, "bound_kind": which}
            if desired > bound:
                desired = bound
                caps.append(
                    "learned campaign bound for Coins (%.1f%% of "
                    "its own $%.2f balance, set by its allocation "
                    "record)"
                    % (100 * float(actx["params"]
                                   ["group_fraction"]),
                       float(actx["worth"])))
        already = max(0.0, groups.get(c.get("group_key") or c.get("symbol"), 0.0))
        if already and desired:
            factor = desired / (desired + already)
            desired *= factor
            how["shared_bet_context"] = {"already_in": round(already,4), "factor": round(factor,4)}
            caps.append("money already on the same shared bet")
        for name, cap in ((c.get("liquidity_cap_name") or "volume allowance", c.get("liquidity")),):
            if cap is not None and desired > cap:
                desired, _ = float(cap), caps.append(name)
        minimum = float(c.get("viable_minimum") or 0.0)
        how.update(desired=round(desired, 2), viable_minimum=minimum,
                   deploy_fraction=c.get("deploy_fraction"),
                   min_lots=c.get("min_lots"))
        rows.append([c, max(0.0, desired), minimum, caps, how, 0.0])
    spot = [c["spot_available"] for c in coins
            if c.get("spot_available") is not None]
    total = min(room, min(spot)) if spot else room
    by_group = {}
    for row in rows:
        by_group.setdefault(row[0].get("group_key")
                            or row[0].get("symbol"), []).append(row)
    for group in sorted(by_group, key=lambda g: -max(
            r[4].get("quality", 0.0) for r in by_group[g])):
        budget = max(0.0, total)  # actual cash left; coins compete
        binding = "actual cash left"
        ranked = sorted(
            by_group[group],
            key=lambda r: (-(r[0].get("expected_dollars_per_day")
                             or 0.0),
                           -r[4].get("quality", 0.0),
                           str(r[0].get("symbol"))))
        chosen, spent = [], 0.0
        for row in ranked:
            c, desired, minimum, caps, how, _ = row
            if how.get("governor_blocked"):
                how["refusal"] = "$0: %s" % how["governor_blocked"]
            elif not desired or desired < minimum:
                how["refusal"] = (
                    "$0: this coin earns $%.2f from its own record, under "
                    "the $%.2f this campaign needs (%s lot%s at the "
                    "$10 minimum buy, only %.0f%% of the capital "
                    "deployed at this volatility). It was not "
                    "inflated to make a trade happen."
                    % (desired, minimum, c.get("min_lots") or 1,
                       "" if (c.get("min_lots") or 1) == 1 else "s",
                       (c.get("deploy_fraction") or 0.0) * 100))
            elif spent + minimum <= budget + 1e-9:
                chosen.append(row); spent += minimum
            else:
                how["refusal"] = (
                    "$0: stronger coins took the %s first, and the "
                    "$%.2f left cannot fund the $%.2f this campaign "
                    "needs to buy real lots. It stays cash, not a "
                    "thinner campaign than the engine can run."
                    % (binding, max(0.0, budget - spent), minimum))
                caps.append(binding)
        if chosen:
            target = min(budget, sum(r[1] for r in chosen))
            headroom = sum(r[1] - r[2] for r in chosen)
            for row in chosen:
                row[5] = row[2] + ((target - spent)
                                   * (row[1] - row[2]) / headroom
                                   if headroom > 0 else 0.0)
                if row[5] < row[1] - 0.005 and binding not in row[3]:
                    row[3].append(binding)
            total -= sum(r[5] for r in chosen)
    return [_coin_result(c, dollars, caps, how)
            for c, _d, _m, caps, how, dollars in rows]


def allocate(cands, limits, open_exposure=0.0, group_exposure=None,
             cash=None, farm=None, now=None):
    """Size 0, 3, 6 or more picks together. Same dollars are never
    spent twice: per-trade, depth, shared-bet, total exposure,
    cash caps all bind, in that order, and
    whatever does not qualify stays cash. Stronger edge, better
    evidence and deeper books size larger; nothing is an equal pot.
    Binary picks scale in proportion; coin campaigns are funded
    whole or not at all (see _allocate_coins), after any binary
    pick in the same batch has taken its room.

    When a farm is given, the sizing governor (governor.py) is
    evaluated once per lane in the batch and its fraction,
    drawdown multiplier, pauses and caps govern every size here.
    Without a farm (offline tests) the unproven floor fraction
    applies and nothing is paused: the governor's protection is
    a live-record judgement, not a constant."""
    allowance = float(limits["allowance"])
    cash = allowance if cash is None else max(0.0, float(cash))
    room = cash  # actual cash only; open money is already out of it
    groups = dict(group_exposure or {})
    tagged = [dict(c, _alloc_index=i) for i, c in enumerate(cands)]
    coins = [c for c in tagged if c.get("lane") == "coins"
             and c.get("calibrated_prob") is None]
    others = [c for c in tagged if c not in coins]
    gov = None
    alloc = None
    if farm is not None:
        from . import governor as _gov
        now = time.time() if now is None else now
        gov = {}
        for lane in {c.get("lane") or "kalshi" for c in tagged}:
            try:
                gov[lane] = _gov.evaluate(farm, lane, now)
            except Exception:
                gov[lane] = None
        # Per-platform accounts (v2.4.0): when the platform
        # migration has run, sizing is judged per platform --
        # its own balance, its own learned parameters. This
        # path is strictly READ-ONLY (the batch it runs inside
        # is one commit): the migration itself runs at chain
        # start and at start_fake_money (money.py), and the
        # allocation parameters are read without seeding.
        try:
            from . import money as _money
            from . import allocation as _alloc_mod
            pm = _money.platform_money(farm.db, now)
            if pm and pm.get("migrated"):
                alloc = {}
                for p in _money.PLATFORMS:
                    alloc[p] = {
                        "worth": pm["platforms"][p]["worth"],
                        "cash": pm["platforms"][p]["cash"],
                        "params": _alloc_mod.params_for(
                            farm, p, now, create=False)}
        except Exception:
            alloc = None
    out = _allocate_proportional(others, limits, room, groups,
                                 gov=gov, alloc=alloc, farm=farm,
                                 now=now) if others else []
    if coins:
        for r in out:
            key = r.get("group_key") or r.get("symbol")
            groups[key] = groups.get(key, 0.0) + r["dollars"]
        if alloc:
            coin_limits = dict(limits)
            coin_limits["account_worth"] = alloc["coins"]["worth"]
            out += _allocate_coins(
                coins, coin_limits,
                max(0.0, alloc["coins"]["cash"]), groups,
                gov=gov, alloc=alloc)
        else:
            spent = sum(r["dollars"] for r in out)
            out += _allocate_coins(coins, limits,
                                   max(0.0, room - spent),
                                   groups, gov=gov)
    out.sort(key=lambda r: r.pop("_alloc_index"))
    return out


class PickChain:
    def __init__(self, hive):
        self.hive, self.farm = hive, hive.farm
        self._in_batch = False
        self._monotonic = time.monotonic
        with self.farm.lock:
            self.farm.db.executescript(SCHEMA)
            self.farm.db.executescript(TRADE_SCHEMA)
            cols = {x[1] for x in self.farm.db.execute(
                "PRAGMA table_info(dynamic_picks)")}
            for name, kind in (("plan", "TEXT"), ("monitor_state", "TEXT"),
                               ("remaining", "REAL"),
                               ("exit_proceeds", "REAL DEFAULT 0"),
                               ("exit_fee", "REAL DEFAULT 0"),
                               ("shadow_result", "TEXT"),
                               ("shadow_pnl", "REAL"),
                               ("outcome_ts", "REAL"),
                               ("external_kind", "TEXT"),
                               ("terminal_reason", "TEXT")):
                if name not in cols:
                    self.farm.db.execute(
                        "ALTER TABLE dynamic_picks ADD COLUMN %s %s"
                        % (name, kind))
            # Typed identity: integer 1 can be a coin campaign,
            # a Polymarket signal and a practice pick at once.
            # The lane is the legacy proof of kind; triggers keep
            # every future write typed without each caller having
            # to remember, and consumers fail closed on mismatch.
            self.farm.db.executescript("""
                UPDATE dynamic_picks SET external_kind=CASE
                    WHEN lane='coins' THEN 'spot_campaign'
                    WHEN lane='polymarket' THEN 'polymarket_signal'
                    WHEN lane LIKE 'shadow-%' THEN 'shadow_pick'
                    ELSE external_kind END
                WHERE external_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS dynamic_picks_external
                    ON dynamic_picks(external_kind, external_id);
                DROP TRIGGER IF EXISTS dynamic_picks_typed_insert;
                CREATE TRIGGER dynamic_picks_typed_insert
                AFTER INSERT ON dynamic_picks
                WHEN NEW.external_id IS NOT NULL BEGIN
                    UPDATE dynamic_picks SET external_kind=CASE
                        WHEN NEW.lane='coins' THEN 'spot_campaign'
                        WHEN NEW.lane='polymarket'
                            THEN 'polymarket_signal'
                        WHEN NEW.lane LIKE 'shadow-%'
                            THEN 'shadow_pick'
                        ELSE NEW.external_kind END
                    WHERE id=NEW.id;
                END;
                DROP TRIGGER IF EXISTS dynamic_picks_typed_update;
                CREATE TRIGGER dynamic_picks_typed_update
                AFTER UPDATE OF lane, external_id ON dynamic_picks
                WHEN NEW.external_id IS NOT NULL BEGIN
                    UPDATE dynamic_picks SET external_kind=CASE
                        WHEN NEW.lane='coins' THEN 'spot_campaign'
                        WHEN NEW.lane='polymarket'
                            THEN 'polymarket_signal'
                        WHEN NEW.lane LIKE 'shadow-%'
                            THEN 'shadow_pick'
                        ELSE NEW.external_kind END
                    WHERE id=NEW.id;
                END;
            """)
            self.farm.db.commit()
            # One allowance: retire separate coin/price-gap/manual
            # cash once, preserving every record (money.py). A
            # farm with no started test is untouched.
            migrate_unified_money(self.farm.db)
            # Per-platform accounts (v2.4.0): split the allowance
            # into per-platform starting balances by lifetime
            # traded dollars, reconciled inside money.py; a
            # failed reconciliation writes nothing.
            try:
                from .money import migrate_platform_money
                migrate_platform_money(self.farm.db)
            except Exception:
                pass

    # -- typed numbers: nothing preselected in the shipped app -------
    def settings(self):
        return {k: fnum(self.farm.get_setting("dyn_" + k, ""))
                for k in FIELDS}

    def effective_limits(self):
        """Account context only -- deliberately not strategy limits.

        Joshua, 2026-12-17: there is not a set of settings affecting
        almost all trades. Allowance/account worth, a chosen vault
        choice and lane state are account facts. Every new pick gets
        its own size, bar and exit from its crew, real market/book/
        fees/time, all recorded learning, actual cash and competing
        picks. Legacy global keys in an old DB are never read here.
        """
        s = dict(self.settings())
        s.update({k: None for k in LEGACY_GLOBAL_FIELDS})
        s["bounds_mode"] = "per_trade"
        s["account_worth"] = s.get("allowance")
        try:
            with self.farm.lock:
                m = unified_money(self.farm.db)
            if m:
                s["account_worth"] = m["worth"]
                s["cash"] = m["cash"]
        except Exception:
            pass
        return s

    def save_settings(self, values):
        for key, value in values.items():
            if key not in FIELDS:
                continue
            text = str(value).strip()
            if not text:
                self.farm.set_setting("dyn_" + key, ""); continue
            n = float(text)
            if key == "vault_pct":
                if not 0 <= n <= 100:
                    raise ValueError(FIELDS[key] + " must be 0 to 100.")
            elif key == "trade_loss_pct":
                if not 0 < n <= 100:
                    raise ValueError(FIELDS[key] + " must be above 0 and at most 100.")
            elif key == "profit_pct" and not 0 < n <= 500:
                raise ValueError("Take-profit percent must be above 0.")
            elif n <= 0:
                raise ValueError(FIELDS[key] + " must be above zero.")
            self.farm.set_setting("dyn_" + key, text)
            if key == "vault_pct":
                self.farm.set_setting("vault_pct_chosen", "1")
            if key in ("trade_loss_pct", "profit_pct"):
                self.farm.set_setting("dyn_%s_chosen" % key, "1")
        return self.settings()

    def enabled(self):
        if self.farm.get_setting("dyn_enabled") != "1":
            return False
        return self.effective_limits().get("allowance") is not None

    def set_enabled(self, on):
        self.farm.set_setting("dyn_enabled", "1" if on else "0")

    def rules(self):
        """Named setups are rule variants, not a limit of four: extra
        rules saved as JSON join the same engine unchanged."""
        rules = [dict(s) for s in SETUPS]
        try:
            extra = json.loads(self.farm.get_setting("dyn_rules", "") or "[]")
        except Exception:
            extra = []
        for r in extra:
            if isinstance(r, dict) and r.get("name") \
                    and r.get("min_edge_pct") is not None \
                    and r.get("entry_minutes_left"):
                rules.append(r)
        return rules

    # -- records --------------------------------------------------------
    def _write(self, sql, args=()):
        """One write. Inside a judging batch it joins that batch's
        single transaction; outside, it commits as it always did.
        The lock is taken either way, so another thread can never
        slip a write into somebody else's batch."""
        with self.farm.lock:
            if not self._in_batch:
                return self.farm.ex(sql, args)
            return self.farm.db.execute(sql, args).lastrowid

    def _role(self, pick_id, role, verdict, reason, numbers=None, ts=None):
        self._write(
            "INSERT INTO dynamic_roles(pick_id,seq,role,verdict,reason,"
            "numbers,ts) VALUES(?,?,?,?,?,?,?)",
            (pick_id, ROLES.index(role), role, verdict, reason,
             json.dumps(numbers or {"pick_id": pick_id,
                                    "recorded": True}, default=str),
             time.time() if ts is None else ts))

    def _keeper_sync(self, pick_id, now=None):
        """That trade's keeper, up to date and indexed. A keeper
        hiccup never undoes a trade that already happened; the
        background pass and every record read sync again."""
        try:
            with self.farm.lock:
                if self.farm.db.in_transaction:
                    return
                sync_trade_record(self.farm.db, pick_id,
                                  time.time() if now is None else now)
                self.farm.db.commit()
        except Exception:
            with self.farm.lock:
                self.farm.db.rollback()

    def picks(self, limit=80):
        rows = self.farm.q("SELECT * FROM dynamic_picks ORDER BY id DESC "
                           "LIMIT %d" % int(limit))
        for r in rows:
            r["numbers"] = json.loads(r["numbers"] or "{}")
        return rows

    def role_records(self, pick_id):
        rows = self.farm.q("SELECT * FROM dynamic_roles WHERE pick_id=? "
                           "ORDER BY id", (pick_id,))
        for r in rows:
            r["numbers"] = json.loads(r["numbers"] or "{}")
        return rows

    def _open(self):
        return self.farm.q("SELECT * FROM dynamic_picks "
                           "WHERE state IN ('pending','open')")

    def _cap_exposure(self, r):
        """What a pick counts against caps: only money that can
        actually work. An unfilled coin campaign's idle reserve
        blocked every other coin behind a $0.01 wall; its deployable
        share counts, the reserve is shown separately."""
        dollars = r.get("dollars") or 0.0
        if r.get("lane") == "coins":
            n = _numbers(r)
            fraction = n.get("deploy_fraction")
            return dollars * fraction if fraction else dollars
        if r.get("state") == "open" and r.get("filled"):
            left = r["filled"] if r.get("remaining") is None \
                else r["remaining"]
            return (r["filled"] * (r["avg_price"] or 0)
                    + (r["fee"] or 0)) * left / r["filled"]
        return dollars

    @staticmethod
    def fill_honesty(r):
        """#44-era fills flagged, never quietly counted as evidence."""
        if not r.get("filled") or not r.get("price") \
                or r.get("avg_price") is None:
            return None
        move = abs(r["avg_price"] - r["price"])
        if move > 0.05 or move / r["price"] > 0.50:
            return ("legacy fill far from the judged price (%.1f to "
                    "%.1f cents); kept on record, not evidence the "
                    "strategy can trade" % (r["price"] * 100,
                                            r["avg_price"] * 100))
        return None

    def money_truth(self, now=None):
        """ONE money truth every lane/screen can read: the one
        allowance in money.py. Cash + working + vault = worth,
        the vault clearly inside worth, price gaps and campaigns
        in the same cash, the retired manual book labelled and
        never summed in. No caller may override a mark: a fresher
        book must be saved, then unified_money reads it for all."""
        now = time.time() if now is None else now
        limits = self.effective_limits()
        with self.farm.lock:
            m = unified_money(self.farm.db, now=now)
        older = {"label": "retired older manual paper book (records "
                          "kept, cash not spendable, never summed in)",
                 "trades": 0, "pnl": 0.0}
        try:
            paper = self.farm.q("SELECT pnl FROM kalshi_paper")
            older.update(trades=len(paper),
                         pnl=round(sum(r["pnl"] or 0 for r in paper), 4))
        except Exception:
            pass
        flags = [{"pick_id": r["id"], "flag": self.fill_honesty(r)}
                 for r in self.farm.q(
                     "SELECT id,filled,price,avg_price FROM "
                     "dynamic_picks WHERE filled>0")
                 if self.fill_honesty(r)]
        if m is None:
            return {"allowance": None, "realized": 0.0, "vault": 0.0,
                    "fees": 0.0, "reserved": 0.0, "deployable": 0.0,
                    "bought": 0.0, "waiting": 0.0, "unrealized": 0.0,
                    "cash": None, "equity": None, "working": 0.0,
                    "bounds": {k: limits.get(k) for k in
                               ("per_trade", "exposure", "correlation",
                                "bounds_mode")},
                    "trades": [], "older_book": older,
                    "legacy_fill_flags": flags}
        trades, unrealized = [], 0.0
        for p in m["positions"]:
            r = p.get("row") or {}
            un = p["value"] - p["cost"]
            unrealized += un
            trades.append({
                "pick_id": r.get("id"),
                "lane": ("price_gaps" if p["kind"] == "arb"
                         else "coins" if p["kind"] == "campaign"
                         else r.get("lane")),
                "symbol": (p.get("campaign") or {}).get("product")
                or r.get("symbol") or r.get("product"),
                "state": r.get("state") or "open",
                "reserved": round(p.get("waiting") or 0, 4),
                "waiting": round(p.get("waiting") or 0, 4),
                "committed": round(p["cost"], 4),
                "deployable": round(p["cost"], 4),
                "in_value": round(p.get("in_value") or 0, 4),
                "sell_now": p.get("sell_now"), "price_ts": p.get("price_ts"),
                "price_source": p.get("price_source"),
                "price_age_seconds": p.get("price_age_seconds"),
                "stale": p.get("stale"), "valuation_state": p.get("valuation_state"),
                "valuation_note": p.get("valuation_note"),
                "sellable": p.get("sellable"), "unsellable": p.get("unsellable"),
                "exit_fees": p.get("exit_fees"),
                "bought": round(p["bought"], 2),
                "worth": round(p["cost"] + un, 4),
                "unrealized": round(un, 4),
                "price_known": p["known"],
                "fees": round(float((p.get("campaign") or {}).get("fees") or 0), 4)
                if p["kind"] == "campaign" else round(
                    float(r.get("buy_fee") or 0) + float(r.get("sell_fee") or 0), 4)
                if p["kind"] == "arb" else round((r.get("fee") or 0)
                              + (r.get("exit_fee") or 0), 4),
                "fill_flag": self.fill_honesty(r)
                if p["kind"] == "pick" else None})
        working = m["working"]
        return {"allowance": m["started"],
                "realized": m["finished_result"],
                "finished_count": m.get("finished_count", 0),
                "partial_result": m["partial_result"],
                "vault": m["vault"], "fees": m["fees"],
                "reserved": round(m["waiting"], 4),
                "committed": round(m["committed"], 4),
                "deployable": round(m["committed"], 4),
                "bought": round(m["bought"], 4),
                "waiting": round(m["waiting"], 4),
                "in_trades": m["in_trades"],
                "unrealized": round(m["unrealized"], 4),
                "working": round(working, 4),
                "cash": round(m["cash"], 4),
                "equity": m["worth"], "worth": m["worth"],
                "equation": m.get("equation"), "cross_check": m.get("cross_check"),
                "valuation_complete": m.get("valuation_complete"),
                "valuation_problems": m.get("valuation_problems") or [],
                "reconciliation_problem": m.get("reconciliation_problem") or "",
                "price_age_seconds": m.get("price_age_seconds"),
                "prices_stale": m.get("prices_stale"),
                "closed_waiting_count": m.get("closed_waiting_count", 0),
                "meaningful_minimum": m["meaningful_minimum"],
                "lane_finished": m["lane_finished"],
                "bounds": {k: limits.get(k) for k in
                           ("per_trade", "exposure", "correlation",
                            "bounds_mode")},
                "trades": trades, "older_book": older,
                "legacy_fill_flags": flags}

    def farm_full_status(self, now=None, waiting=None):
        limits = self.effective_limits()
        truth = self.money_truth(now)
        room = round(max(0.0, truth["cash"] or 0.0), 2) if truth["cash"] is not None else None
        full = bool(room is not None and room < 10)
        return {"full": full, "room": room, "waiting": waiting or [],
                "cash": truth["cash"], "deployable": truth["deployable"],
                "bought": truth["bought"],
                "text": ("Farm full: $%.2f of deployable room left, "
                         "%s. No new campaign can fund a real "
                         "position until room frees up." % (room,
                             ", ".join(map(str, waiting)) + " waiting"
                             if waiting else "nothing qualified waiting"))
                if full else
                ("Cash is a valid position: $%.2f free and nothing "
                 "qualified is waiting."
                 % (truth["cash"] or 0))}

    def summary(self, now=None):
        """Counts plus the ONE allowance's cash (money.py): an open
        price-gap pair or campaign ties up the same cash a Kalshi
        pick would spend, so lanes can never double-spend it."""
        now = time.time() if now is None else now
        s = self.settings()
        rows = self.farm.q(
            "SELECT state, COUNT(*) n, COALESCE(SUM(pnl),0) pnl "
            "FROM dynamic_picks GROUP BY state")
        by = {r["state"]: r for r in rows}
        day = local_date(now)
        today = sum(r["pnl"] or 0 for r in self.farm.q(
            "SELECT pnl, created, outcome_ts FROM dynamic_picks "
            "WHERE state='settled'")
            if local_date(r.get("outcome_ts") or r["created"]) == day)
        with self.farm.lock:
            m = unified_money(self.farm.db, now=now)
        return {"allowance": s["allowance"],
                "pnl": round(m["finished_result"], 4) if m else 0.0,
                "vault": m["vault"] if m else 0.0,
                "working": round(m["working"], 4) if m else 0.0,
                "reserved": round(m["waiting"], 4) if m else 0.0,
                "waiting": round(m["waiting"], 4) if m else 0.0,
                "in_trades": m["in_trades"] if m else 0.0,
                "bought": m["bought"] if m else 0.0,
                "committed": m["committed"] if m else 0.0,
                "unrealized": m["unrealized"] if m else 0.0,
                "fees": m["fees"] if m else 0.0,
                "cap_working": round(m["committed"], 2) if m else 0.0,
                "deployable": round(m["committed"], 2) if m else 0.0,
                "worth": m["worth"] if m else None,
                "today": round(today, 4),
                "picks": sum(r["n"] for r in rows),
                "settled": (by.get("settled") or {}).get("n", 0),
                "open": (m or {}).get("open_count", 0),
                "waiting_count": (m or {}).get("waiting_count", 0),
                "pending": (by.get("pending") or {}).get("n", 0),
                "no_fill": (by.get("no_fill") or {}).get("n", 0),
                "refused": (by.get("refused") or {}).get("n", 0),
                "cash": None if m is None else round(m["cash"], 2)}

    def scorecards(self):
        """Independent rule scorecards. They share one budget in the
        portfolio, so these rows are evidence per rule and are never
        summed into a second portfolio profit."""
        out = {}
        campaigns = {}
        try:
            campaigns = {c["id"]: c for c in self.farm.q(
                "SELECT * FROM spot_campaigns")}
        except Exception:
            pass
        seen_campaigns = set()
        for r in self.farm.q("SELECT * FROM dynamic_picks"):
            d = out.setdefault(r["rule"], {"rule": r["rule"], "judged": 0,
                                           "refused": 0, "trades": 0,
                                           "settled": 0, "pnl": 0.0,
                                           "fees": 0.0})
            d["judged"] += 1
            d["refused"] += r["state"] in ("refused", "no_fill")
            campaign = campaigns.get(r.get("external_id")) \
                if r.get("lane") == "coins" and r.get(
                    "external_kind") in (None, "", "spot_campaign") else None
            try:
                lots = json.loads((campaign or {}).get("lots") or "[]")
            except Exception:
                lots = []
            qty = sum(float(x.get("qty") or 0) for x in lots
                      if isinstance(x, dict))
            bought = bool(r["filled"]) or bool(
                campaign and (qty or float(campaign.get("fees") or 0)))
            d["trades"] += bought
            d["settled"] += r["state"] == "settled"
            if r["state"] == "settled":
                d["pnl"] = round(d["pnl"] + (r["pnl"] or 0), 4)
            if campaign and campaign["id"] not in seen_campaigns:
                seen_campaigns.add(campaign["id"])
                d["fees"] = round(d["fees"]
                                  + float(campaign.get("fees") or 0), 4)
            elif r["state"] in ("settled", "open") and r.get("filled"):
                d["fees"] = round(d["fees"] + (r["fee"] or 0)
                                  + (r.get("exit_fee") or 0), 4)
        return sorted(out.values(), key=lambda d: d["rule"])


    # -- learning from finished and skipped picks -----------------------
    def _learning(self, c, now):
        # No lookahead, timeframes apart, and ONE row per market:
        # the audit counted 215 graded polls over 21 markets as
        # independent evidence, side-narrowing hid full losses
        # (taken=1 after two), and coin thresholds were binary
        # units no coin could ever reach. Taken losses pool across
        # sides for lane risk with shrinkage; skipped rows keep one
        # decision band per market; coin bars are coin units.
        rows = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane=? AND rule=? "
            "AND created<? AND (outcome_ts IS NULL OR outcome_ts<=?) "
            "AND (pnl IS NOT NULL OR shadow_pnl IS NOT NULL)",
            (c.get("lane"), c.get("rule"), now, now))
        if c.get("timeframe"):
            rows = [r for r in rows
                    if _row_timeframe(r) == c["timeframe"]]
        coin = c.get("lane") == "coins"

        def dedupe(items, key):
            by = {}
            for r in items:
                k = key(r)
                if k not in by or (r.get("created") or 0) >= \
                        (by[k].get("created") or 0):
                    by[k] = r
            return list(by.values())

        def skip_key(r):
            n = _numbers(r)
            if coin:
                tf = n.get("timeframe_seconds") or 3600
                return (r["symbol"], int((r["created"] or 0) // tf))
            return (r["symbol"], time_left_bucket(n.get("seconds_left")))

        taken = dedupe([r for r in rows if r["state"] == "settled"
                        and r["pnl"] is not None],
                       lambda r: (r["symbol"], r["created"]) if coin
                       else r["symbol"])
        # Coin campaigns on one coin at different times are different
        # campaigns; a Kalshi window is one market however often polled.
        taken.sort(key=lambda r: (r.get("outcome_ts") or r["created"],
                                  r["id"]))
        skipped = dedupe([r for r in rows
                          if r["shadow_pnl"] is not None], skip_key)
        spent = sum(r["dollars"] or 0 for r in taken)
        ret = sum(r["pnl"] or 0 for r in taken) / spent if spent else 0.0
        shadow = (sum(r["shadow_pnl"] or 0 for r in skipped)
                  / len(skipped) if skipped else 0.0)
        factor, extra, notes = 1.0, 0.0, []
        bad, hard, soft = ((-0.04, 0.0025, 0.001) if coin
                           else (-0.15, 0.05, 0.02))
        if len(taken) >= 5 and ret <= bad:
            factor, extra = 0.25, hard
            notes.append("%d similar finished trades lost money, so "
                         "this gets less and needs a better price"
                         % len(taken))
        elif taken and ret < 0:
            # Pooled with shrinkage: one loss moves a little, three
            # straight full losses move a lot. No hard >=3 cliff and
            # no side split hiding the lane's own record.
            shrink = len(taken) / (len(taken) + 3.0)
            factor = round(1.0 - 0.65 * shrink, 4)
            extra = round(soft * (0.5 + shrink), 6)
            notes.append("%d similar finished trade(s), all sides, "
                         "are behind, so this gets less and needs "
                         "a better price" % len(taken))
        elif taken and ret > 0:
            # Earned, continuous: more independent wins and better
            # return scale size up (caps/cash still bind); one win
            # barely moves it, no cliff at 10.
            factor = round(1.0 + min(0.75, ret) * len(taken)
                           / (len(taken) + 20.0), 4)
            notes.append("%d similar finished trades are ahead "
                         "%.0f%%, so size scales up with that record"
                         % (len(taken), 100 * ret))
        timing_factor, skipped_risk = 1.0, 0.0
        trigger = 0.003 if coin else 0.03
        if len(skipped) >= 5 and shadow > trigger:
            extra /= 2
            notes.append("%d skipped similar picks (one per market) "
                         "often would have won, so the extra "
                         "strictness and watching time are eased a "
                         "little" % len(skipped))
        elif len(skipped) >= 5 and shadow < -trigger:
            skipped_risk = _clamp(-shadow / (0.01 if coin else 0.10))
            extra = max(extra, (0.001 if coin else 0.01) * skipped_risk)
            factor = min(factor, 1.0 - 0.15 * skipped_risk)
            notes.append("%d skipped similar picks (one per market) "
                         "mostly would have lost, so the checks were "
                         "right and this gets less and needs more "
                         "watching time"
                         % len(skipped))

        def was_late(r):
            n = _numbers(r)
            timing = n.get("dynamic_timing") or {}
            frac = timing.get("time_left_fraction")
            if frac is None and n.get("seconds_left") is not None \
                    and n.get("timeframe_seconds"):
                frac = n["seconds_left"] / n["timeframe_seconds"]
            return frac is not None and frac <= 0.25
        late_taken = [r for r in taken if r["pnl"] < 0 and was_late(r)]
        late_skipped = [r for r in skipped
                        if r["shadow_pnl"] < 0 and was_late(r)]
        late_risk = _clamp((len(late_taken)
                            + 0.5 * len(late_skipped)) / 4.0)
        # Late losses already counted above once; no second
        # penalty and no entry-minutes gate.
        # Consecutive-loss brake: this lane and length only, dynamic
        # cooldown from the timeframe, never a daily-loss stop and
        # never another lane's problem.
        streak = 0
        for r in reversed(taken):
            if (r["pnl"] or 0) < 0:
                streak += 1
            else:
                break
        losses = int(fnum(self.farm.get_setting(
            "dyn_brake_losses", "")) or BRAKE_TEST_DEFAULT["losses"])
        spans = float(fnum(self.farm.get_setting(
            "dyn_brake_cooldown_timeframes", ""))
            or BRAKE_TEST_DEFAULT["cooldown_timeframes"])
        tf_seconds = float(c.get("timeframe_seconds")
                           or (3600 if coin else 900))
        cooldown = spans * tf_seconds
        last = (taken[-1].get("outcome_ts") or taken[-1]["created"]
                if taken else None)
        # The brake actually engages (v2.4.7, audit §3B): before
        # this the computed streak/cooldown was discarded and
        # brake_active was hard-coded False, so the block below
        # could never execute. It engages exactly on its own
        # computed terms -- the lane's own consecutive-loss streak
        # at or over the brake count, while the cooldown (spans of
        # this pick's own timeframe, counted from the last taken
        # outcome) has not yet run out. Per lane and length only;
        # never a daily-loss stop.
        brake_active = bool(
            taken and streak >= losses and last is not None
            and (now - last) < cooldown)
        approved = {"extra_edge": 0.0, "items": []}
        try:
            from .dreaming import approved_learning_adjustments
            approved = approved_learning_adjustments(
                self.farm, c.get("lane"), c.get("timeframe"))
            if approved.get("extra_edge"):
                extra += float(approved["extra_edge"])
                notes.append("your approved memory note raises the bar "
                             "by %.4f for this lane and length"
                             % float(approved["extra_edge"]))
        except Exception:
            pass
        brake_error = None
        if brake_active:
            brake_error = (
                "Consecutive-loss brake: %d %s %s trades lost in a "
                "row, so this lane rests about %.0f more seconds "
                "(%s). Other lanes keep running; this is not a "
                "daily-loss stop."
                % (streak, c.get("lane"), c.get("timeframe") or "",
                   cooldown - (now - last),
                   BRAKE_TEST_DEFAULT["label"]
                   if not self.farm.get_setting("dyn_brake_losses", "")
                   else "your saved brake number"))
            notes.append(brake_error)
        # All recorded data, not only taken/skipped (Joshua,
        # 2026-12-17): settled windows picked or not, books/spread,
        # Bitcoin minutes, coins/Polymarket/gaps, worker records,
        # gaps and Dreaming are read; what speaks to this pick
        # raises its bar and cuts its size, visibly in its numbers.
        try:
            from .architecture import AnalyzerTeam
            wide = AnalyzerTeam(self.farm, c.get("lane") or "kalshi", ensure=False
                                ).wide_adjustment(c, now)
        except Exception:
            wide = {"factor": 1.0, "extra_edge": 0.0, "notes": [],
                    "facts": {}, "sources": {}, "trail": None}
        # Own/skipped and all-data overlap: strongest single
        # bounded adjustment. Positive earned factor survives only
        # if all-data does not contradict it.
        from .learning import MAX_EXTRA_EDGE
        factor = min(factor, wide["factor"]) if wide["factor"] < 1 \
            else factor
        extra = min(0.0025 if coin else MAX_EXTRA_EDGE,
                    max(extra, wide["extra_edge"]))
        notes.extend(wide["notes"])
        # The packet worker's proven counter for this pick's
        # cell (packet_learning.py): a counter proven on the
        # packets' held-out record demands its measured
        # shortfall as extra edge on this candidate and shrinks
        # its size factor to the share of the price the record
        # justifies.  Negative packet evidence only -- an
        # unproven counter, a positive cell, or no packet cell
        # changes nothing here.
        packet_counter = None
        packet_extra = 0.0
        try:
            from . import packet_learning
            packet_counter = packet_learning.active_counter(
                self.farm, c.get("lane") or "kalshi",
                c.get("price"))
        except Exception:
            packet_counter = None
        if packet_counter:
            if packet_counter.get("kind") == "extra_demand":
                packet_extra = float(
                    packet_counter.get("extra_demand") or 0.0)
            if packet_counter.get("size_factor") is not None \
                    and float(packet_counter["size_factor"]) < 1:
                factor = round(
                    factor * float(packet_counter["size_factor"]),
                    4)
            notes.append("packet counter: "
                         + (packet_counter.get("plain") or ""))
        learned_plan = {}
        if coin and factor < 1.0:
            if c.get("campaign_drawdown_pct") is not None:
                learned_plan["campaign_drawdown_pct"] = round(float(c["campaign_drawdown_pct"]) * (0.65 + 0.35 * factor), 4)
            if c.get("campaign_goal_pct") is not None:
                learned_plan["campaign_goal_pct"] = round(float(c["campaign_goal_pct"]) * (0.75 + 0.25 * factor), 4)
        return dict(learned_plan, **{"learning_factor": round(factor, 4),
                "all_data": wide["facts"],
                "learning_trail": wide.get("trail"),
                "recorded_sources": wide["sources"],
                "all_data_extra_edge": wide["extra_edge"],
                "all_data_size_factor": wide["factor"],
                "learning_extra_edge": round(extra, 6),
                "packet_counter": packet_counter,
                "packet_counter_extra_edge": round(packet_extra, 6),
                "learning_timing_factor": round(
                    min(1.6, timing_factor), 4),
                "learning_taken": len(taken),
                "learning_skipped": len(skipped),
                "learning_markets": len({r["symbol"]
                                         for r in taken + skipped}),
                "learning_late_taken_losses": len(late_taken),
                "learning_late_skipped_losses": len(late_skipped),
                "learning_return": round(ret, 4),
                "shadow_average": round(shadow, 6),
                "approved_learning": approved,
                "consecutive_losses": streak,
                "brake_active": brake_active,
                "brake_error": brake_error,
                "brake": {"losses": losses,
                          "cooldown_seconds": cooldown,
                          "label": BRAKE_TEST_DEFAULT["label"]},
                "learning_reason": ("Learned from the graded record: "
                                    + "; ".join(notes) + "."
                                    if notes else
                                    "Not enough similar finished "
                                    "trades to change this pick.")})

    def learning_patterns(self):
        """Dreaming's input, split by timeframe as well as lane and
        rule: a fast market's record never dresses up a longer one."""
        groups, seen = {}, set()
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE "
                             "pnl IS NOT NULL OR shadow_pnl IS NOT NULL "
                             "ORDER BY created DESC, id DESC"):
            n = _numbers(r)
            key = (r["lane"], r["symbol"], _row_timeframe(r),
                   "taken" if r["state"] == "settled" else
                   time_left_bucket(n.get("seconds_left"))
                   if r["lane"] == "kalshi" else
                   int((r["created"] or 0)
                       // (n.get("timeframe_seconds") or 3600)))
            if key in seen:
                continue
            seen.add(key)
            d = groups.setdefault((r["lane"], r["rule"], _row_timeframe(r)),
                                  {"taken": 0, "pnl": 0.0, "skipped": 0,
                                   "shadow": 0.0})
            if r["state"] == "settled" and r["pnl"] is not None:
                d["taken"] += 1; d["pnl"] += r["pnl"] or 0
            if r["shadow_pnl"] is not None:
                d["skipped"] += 1; d["shadow"] += r["shadow_pnl"] or 0
        return [{"lane": k[0], "rule": k[1], "timeframe": k[2], **v}
                for k, v in groups.items()
                if v["taken"] >= 3 or v["skipped"] >= 5]

    def _plan(self, c, limits):
        uncertainty = c.get("uncertainty") or 0.05
        edge = max(0.0, c.get("calibrated_edge", c.get("edge")) or 0.0)
        confidence = max(0.55, min(1.0, 1.0 - uncertainty * 1.5))
        strength = 0.8 + 0.2 * min(1.0, edge / 0.15)
        _price = c.get("price") or 0.5
        _cost = _price + fee_per(_price) if 0 < _price < 1 else 0.5
        stop_cents = min(0.15, max(0.03, abs(c.get("spread") or 0.01)
                                   + 2 * fee_per(_price)
                                   + uncertainty / 2))
        target_cents = min(0.30, max(0.03, edge + uncertainty / 2))
        loss_pct = round(max(8.0, min(60.0, stop_cents / _cost * 100)), 2)
        profit_pct = round(max(8.0, min(120.0, target_cents / _cost * 100)), 2)
        _learn = c.get("learning_factor")
        if _learn is not None and float(_learn) < 1.0:
            # Finished records change the exit too, not only size:
            # a losing similar record gets out sooner both ways.
            loss_pct = round(loss_pct * (0.65 + 0.35 * float(_learn)), 2)
            profit_pct = round(profit_pct * (0.75 + 0.25 * float(_learn)), 2)
        coin = c.get("lane") == "coins"
        saved = c.get("numbers") if isinstance(c.get("numbers"), dict) \
            else _numbers(c)
        timing = None if coin else (c.get("dynamic_timing")
                                    or saved.get("dynamic_timing"))
        if timing:
            # Rough or late picks stop tighter and take profit
            # sooner; calm picks with time keep the fuller plan.
            loss_pct = round(loss_pct * (1.0 - 0.35 * timing["risk"])
                             * (0.75 + 0.25 * timing["time_factor"]), 2)
            profit_pct = round(profit_pct
                               * (1.0 - 0.25 * timing["risk"])
                               * (0.8 + 0.2 * timing["time_factor"]), 2)
        if coin and c.get("campaign_drawdown_pct") is not None:
            # The campaign engine, not this plan, pulls a coin trade
            # out, so the plan says what that engine will really do:
            # its own drawdown, profit goal and days where known.
            loss_pct = float(c["campaign_drawdown_pct"])
            if c.get("campaign_goal_pct") is not None:
                profit_pct = float(c["campaign_goal_pct"])
        price = c.get("price") or 0
        # How far the chance may dip under cost before it is out:
        # a calm pick gets room, a rough or wide-gap one does not.
        dip = (_clamp(0.05 - 0.035 * timing["risk"]
                      - 0.1 * abs(c.get("spread") or 0.0), 0.008, 0.05)
               if timing else 0.02)
        return {
            "dollars": c["dollars"], "contracts": c.get("contracts"),
            "asset": c.get("asset"), "timeframe": c.get("timeframe"),
            "stop_loss_pct": loss_pct, "stop_cents": round(stop_cents, 4),
            "target_cents": round(target_cents, 4),
             "settings_source": "this trade only: crew, real price/book, exact fees, time, evidence, learning records, actual cash and competing picks",
            "own_settings": {
                "size_dollars": c["dollars"], "bar": c.get("min_edge"),
                "learning_extra_edge": c.get("learning_extra_edge"),
                "learning_factor": c.get("learning_factor"),
                "price": c.get("price"), "spread": c.get("spread"),
                "book_depth": c.get("liquidity"),
                "fee_per": fee_per(_price) if 0 < _price < 1 else c.get("fee_pct"),
                "seconds_left": c.get("seconds_left"),
                "sizing": c.get("sizing"), "limits_hit": c.get("caps"),
                "why": c.get("learning_reason"),
                "learning_trail": c.get("learning_trail")},
            "stop_loss_dollars": round(c["dollars"] * loss_pct / 100, 2),
            "worst_loss_if_no_exit": c["dollars"],
            "profit_pct": profit_pct,
            "profit_dollars": round(c["dollars"] * profit_pct / 100, 2),
            "stop_chance": round(max(0.01, price + fee_per(price) - dip), 4)
            if c.get("calibrated_prob") is not None else None,
            "exit_seconds_left": None if coin else
            (timing["exit_seconds_left"] if timing else POLL_SECONDS),
            "latest_safe_entry_seconds":
                timing["latest_safe_entry_seconds"] if timing else None,
            "price_tolerance":
                timing["price_tolerance"] if timing else None,
            "price_tolerance_pct":
                timing["price_tolerance_pct"] if timing else None,
            "pause_age_seconds":
                timing["pause_age_seconds"] if timing else None,
            "pause_apart_seconds":
                timing["pause_apart_seconds"] if timing else None,
            "dynamic_timing": timing,
            "campaign_days": c.get("campaign_days") if coin else None,
            "campaign_goal_pct": c.get("campaign_goal_pct") if coin else None,
            "campaign_drawdown_pct":
                c.get("campaign_drawdown_pct") if coin else None,
            "horizon_plan": c.get("horizon_plan") if coin else None,
            "pause": ("the real book or the Bitcoin price over %.0f "
                      "seconds old, or over %.0f seconds apart; "
                      "add nothing (a lagging shown quote alone "
                      "never pauses it -- the book is the truth)"
                      % (timing["pause_age_seconds"],
                         timing["pause_apart_seconds"])
                      if timing else
                      "old, missing or unclear prices; add nothing"),
            "must_stay_true": ["fresh prices", "chance still beats the "
                               "price after fees", "someone is buying",
                               "past results still back it"],
            "alert_delivery": c.get("alert_delivery"),
            "exit_fallback": "off unless you explicitly chose "
                             "one; Ask me first sells nothing",
            "target": c.get("target_dollars"),
            "expected_dollars_per_day":
                c.get("expected_dollars_per_day"),
            "strategy_evidence": c.get("strategy_evidence"),
            "learning": c.get("learning_reason")}

    def recover_stale_judging(self, now=None):
        """Close what a dead check left half done, at the next cycle.

        Judging is now one transaction (see evaluate), so a killed
        or failed batch leaves no pick at all; a visible 'judging'
        row is legacy or crashed work, never a batch in progress in
        another process or the window -- uncommitted work is
        invisible. 90 seconds is past the minute kill plus margin,
        so recovery lands on the next minute or two, not ten minutes
        later, and a young row is still left alone.

        Two interrupted shapes, both with no half-judged money:

        * still judging -- refused in plain words, $0 in, never
          quietly finished on prices that are long gone;
        * a coin sized 'pending' with no campaign linked, the gap
          between judging and starting its campaign. If the campaign
          really was started (same coin, same moment, same dollars,
          linked to no other pick) it is linked and watched, because
          that fake money is in; if not, the pick is refused with
          nothing in, instead of blocking that coin forever.

        A pending Kalshi pick is legitimate -- it is waiting for the
        next real book -- and is never touched here. Every recovered
        trade's own keeper record is brought up to date in the same
        transaction as the recovery itself."""
        now = time.time() if now is None else now
        cutoff = now - JUDGING_STALE_SECONDS
        done = 0
        rows = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE created IS NOT NULL "
            "AND created<=? AND (state='judging' OR (lane='coins' "
            "AND state='pending' AND external_id IS NULL)) "
            "ORDER BY id", (cutoff,))
        for r in rows:
            campaign = None
            if r["state"] == "pending" and self.farm.one(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='spot_campaigns'"):
                campaign = self.farm.one(
                    "SELECT * FROM spot_campaigns WHERE product=? "
                    "AND started=? AND start_money=? AND id NOT IN "
                    "(SELECT external_id FROM dynamic_picks "
                    "WHERE lane='coins' AND external_id IS NOT NULL) ORDER BY id",
                    (r["symbol"], r["created"], r["dollars"]))
            if campaign:
                why = ("Recovered: this coin's campaign really was "
                       "started, but the check died before linking it. "
                       "It is linked and watched under its own plan; "
                       "no new money went in.")
                state, external, monitor, verdict = (
                    "open", campaign["id"], "HOLD", "pass")
            elif r["state"] == "pending":
                why = ("Interrupted: this coin was sized but its "
                       "campaign never started, so it was closed with "
                       "no trade and no money moved. A fresh check "
                       "judges current prices instead.")
                state, external, monitor, verdict = (
                    "refused", None, None, "refuse")
            else:
                why = ("Interrupted: this check never finished (still "
                       "judging when the next checks came), so it was "
                       "closed with no trade and no money moved. A "
                       "fresh check judges current prices instead.")
                state, external, monitor, verdict = (
                    "refused", None, None, "refuse")
            with self.farm.lock:
                if self.farm.db.in_transaction:
                    continue    # somebody else's transaction; next cycle
                self.farm.db.execute("BEGIN IMMEDIATE")
                try:
                    cur = self.farm.db.execute(
                        "UPDATE dynamic_picks SET state=?,reason=?,"
                        "external_id=?,monitor_state=? WHERE id=? "
                        "AND state=? AND external_id IS NULL",
                        (state, why, external, monitor, r["id"],
                         r["state"]))
                    if cur.rowcount:
                        self._in_batch = True
                        try:
                            self._role(
                                r["id"],
                                "Paper Execution" if campaign
                                else "Coordinator", verdict, why,
                                {"created": r["created"],
                                 "age_seconds": round(now - r["created"], 1),
                                 "campaign": external,
                                 "recovered": r["state"]}, now)
                            sync_trade_record(self.farm.db, r["id"], now)
                        finally:
                            self._in_batch = False
                        done += 1
                    self.farm.db.commit()
                except Exception:
                    self.farm.db.rollback()
                    raise
        return done

    # -- the chain --------------------------------------------------------
    def _judge_deadline(self, now, deadline=None):
        """When this batch must be done judging, on the monotonic
        clock. A caller that knows its own budget (a recording
        minute) may pass one; otherwise judging gets its own hard
        budget, and a batch whose ``now`` is a recent real minute
        start must also leave that minute room to commit. A ``now``
        far from the wall clock (a test, a replay) gets the judging
        budget alone."""
        started = self._monotonic()
        end = started + EVALUATE_BUDGET_SECONDS
        if deadline is not None:
            return min(end, deadline)   # the caller's budget wins
        elapsed = time.time() - now
        if 0 <= elapsed <= 3600:
            end = min(end, started
                      + MINUTE_JUDGE_DEADLINE_SECONDS - elapsed)
        return end

    def _check_deadline(self, deadline):
        if deadline is not None and self._monotonic() >= deadline:
            raise TimeoutError(
                "Judging ran out of its time budget, so the whole "
                "batch was put back: no pick, no half-judged trade "
                "and no money moved. The next check judges current "
                "prices instead.")

    def evaluate(self, cands, now=None, execute="pending",
                 deadline=None):
        """Judge a batch in committed slices (2026-12-20).

        One transaction per slice for every pick, gate, sizing,
        plan and each trade's own keeper record of that slice, with
        one commit at each slice's end. That keeps the fix for the
        fifteen live coin picks of 2026-12-15 (each role used to
        commit on its own -- about eighty commits a coin batch, on
        a disk measured near 0.4 seconds a commit) without the
        all-or-nothing failure that replaced it: a kill, a crash,
        an exception or the time budget rolls back only the slice
        in flight, slices already committed stay judged, and the
        unjudged rest are absent from the result so their lanes
        present them again next cycle. Recovery of older
        interrupted work runs first, in its own transactions.

        The batch holds the farm lock and the writer while it does
        local math only (no network is touched here); the deadline
        bounds that, and other processes read through WAL and wait
        out a write on their busy timeout."""
        now = time.time() if now is None else now
        self.recover_stale_judging(now)
        cands = list(cands or [])
        if not cands or entries_held(self.farm):
            # The one entries hold: no new pick row of any lane.
            # Recording, grading and open monitoring are elsewhere
            # and keep running.
            return []
        for c in cands:
            c["strategy_variant_id"] = candidate_variant(c)
            ok, why, numbers = paper_capital_verdict(
                self.farm, c["strategy_variant_id"], c.get("lane"),
                c.get("timeframe"))
            c["proof"] = numbers
            c["proof_error"] = None if ok else why
            c["proof_reason"] = why if ok else None
            c["evidence_class"] = numbers.get("evidence_class")
            factor = numbers.get("size_factor", 1.0)
            own = c.get("evidence_factor")
            if own is not None and ok:
                # This candidate's own measured record (coin
                # walk-forward, a lane with no calibration yet):
                # the better positive record speaks, a negative
                # one always shrinks.
                factor = own if own < 0.75 else max(factor, own)
            c["proof_size_factor"] = factor
        # Live path, not decoration: every batch (coins, Kalshi,
        # price gaps) is ranked in expected $/day after fees before
        # gates/sizing, so capital goes to the best qualified first.
        # Benched/proven-negative keep their reason; gates still run.
        cands = self.ranked_portfolio(cands, now)
        deadline = self._judge_deadline(now, deadline)
        self._check_deadline(deadline)
        # Judged in slices, not all-or-nothing (2026-12-20): the
        # batch used to be ONE transaction, so on the slow disk a
        # batch that ran past its time budget rolled back EVERY
        # candidate -- the longer Kalshi lane discarded whole
        # batches for two days and no pick ever landed. Now each
        # slice commits on its own: a slice is one candidate until
        # this batch's own measured per-candidate time says a
        # bigger slice fits the time left, and when the budget
        # runs out the slices already judged STAY judged -- the
        # rest are simply not in the returned list, so their lanes
        # present them again next cycle instead of the whole batch
        # being put back. A timeout in the FIRST slice still
        # raises, exactly as before: nothing was judged, and the
        # caller's own timeout handling decides what rests.
        judged = []
        idx = 0
        slice_size = 1
        while idx < len(cands):
            chunk = cands[idx:idx + slice_size]
            started = self._monotonic()
            try:
                out = self._evaluate_chunk(chunk, now, execute,
                                           deadline)
            except TimeoutError:
                if judged:
                    break
                raise
            judged.extend(out)
            idx += len(chunk)
            left = deadline - self._monotonic()
            if left <= 0:
                break
            per = (self._monotonic() - started) / max(1, len(chunk))
            if per > 0:
                slice_size = max(1, min(len(cands) - idx,
                                        int(left / per)))
            else:
                slice_size = len(cands) - idx
        return judged

    def _evaluate_chunk(self, cands, now, execute, deadline):
        """One slice of a batch, atomically: every pick, gate,
        sizing, plan and keeper record of the slice in one
        transaction with one commit -- the discipline that fixed
        the eighty-commits-a-batch disk problem -- but the slice,
        not the whole batch, is the unit that a kill, a crash or
        the time budget can roll back."""
        with self.farm.lock:
            if self.farm.db.in_transaction:
                # A caller already owns a transaction; joining it
                # keeps the slice atomic with that caller's work.
                self._in_batch = True
                try:
                    out = self._evaluate_batch(cands, now, execute,
                                               deadline)
                    self._mark_dirty(out, now); return out
                finally:
                    self._in_batch = False
            self.farm.db.execute("BEGIN IMMEDIATE")
            self._in_batch = True
            try:
                out = self._evaluate_batch(cands, now, execute, deadline)
                self._mark_dirty(out, now)
                self._check_deadline(deadline)
                self.farm.db.commit()
                return out
            except BaseException:
                self.farm.db.rollback()
                raise
            finally:
                self._in_batch = False

    def _mark_dirty(self, rows, now=None):
        try:
            from .records import mark_trade_dirty
            for r in rows or []:
                if isinstance(r, dict) and r.get("id"):
                    mark_trade_dirty(self.farm.db, r["id"], "judged", now)
        except Exception:
            pass  # keeper detection catches misses anyway

    def _market_conflict(self, c, now):
        """One coordinator decision per Kalshi market.

        An open/waiting directional trade in either Kalshi book, or
        an open Yes+No pair, owns that market and its depth.  After
        a real exit, the same market needs three minutes and a
        material move (10 cents of ask or 10 points of chance used)
        before it can be bought again; an unchanged stop-out cannot
        churn straight back in.
        """
        if c.get("lane") != "kalshi" or not c.get("symbol"):
            return None
        rows = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE symbol=? AND lane IN "
            "('kalshi','shadow-kalshi') AND state IN ('pending','open')",
            (c["symbol"],))
        if rows:
            r = rows[0]
            return ("This market already has a %s trade %s, so the "
                    "coordinator will not buy the same or opposite "
                    "side or spend its book depth twice."
                    % (str(r.get("side") or "").title(),
                       "waiting" if r["state"] == "pending" else "open"))
        try:
            pair = self.farm.one(
                "SELECT id FROM arb_trades WHERE product=? AND state='OPEN'",
                (c["symbol"],))
        except Exception:
            pair = None
        if pair:
            return ("This market already has an open Yes+No pair, so "
                    "its cash and book depth are not spent again.")
        old = self.farm.one(
            "SELECT * FROM dynamic_picks WHERE symbol=? AND lane IN "
            "('kalshi','shadow-kalshi') AND state='settled' "
            "AND COALESCE(filled,0)>0 ORDER BY COALESCE(outcome_ts,created) "
            "DESC LIMIT 1", (c["symbol"],))
        if not old:
            return None
        ended = float(old.get("outcome_ts") or old.get("created") or 0)
        old_numbers = _numbers(old)
        moved = max(abs(float(c.get("price") or 0)
                        - float(old.get("avg_price") or old.get("price") or 0)),
                    abs(float(c.get("p_used") or 0)
                        - float(old_numbers.get("p_used") or 0))
                    if c.get("p_used") is not None
                    and old_numbers.get("p_used") is not None else 0.0)
        return None  # fresh book/bar/Risk judge re-entry; no invented clock

    def _evaluate_batch(self, cands, now, execute, deadline):
        limits = self.effective_limits()
        if limits.get("allowance") is None:
            return []
        summary, opened = self.summary(now), self._open()
        groups = {}
        for r in opened:
            groups[r["group_key"]] = groups.get(r["group_key"], 0) \
                + self._cap_exposure(r)
        survivors, made = [], []
        for c in cands:
            self._check_deadline(deadline)
            c = dict(c)
            c["portfolio_error"] = c.get("portfolio_error") or \
                self._market_conflict(c, now)
            c.update(self._learning(c, now))
            if c.get("brake_error") and not c.get("risk_error"):
                c["risk_error"] = c["brake_error"]
            from .alerts import alert_delivery_state
            c["alert_delivery"] = alert_delivery_state()
            if c.get("min_edge") is not None:
                # Learning raises the bar in every lane, Kalshi
                # included.  Excluding Kalshi was why 1 win in 13
                # still bought the same cheap longshot (2026-12-17).
                c["min_edge"] = c["min_edge"] + c["learning_extra_edge"]
            if c.get("fill_min_edge") is not None:
                # The next book must clear the same bar, learning and
                # all, or the pick simply does not fill.
                c["fill_min_edge"] = c["fill_min_edge"] \
                    + c["learning_extra_edge"]
            if c.get("packet_counter_extra_edge"):
                # The packet counter's proven demand rides on
                # top of the same bars, decision and fill alike:
                # this cell's packet record measured prices
                # overstating outcomes by this much, and the
                # counter proved itself on held-out record.
                if c.get("min_edge") is not None:
                    c["min_edge"] = c["min_edge"] \
                        + c["packet_counter_extra_edge"]
                if c.get("fill_min_edge") is not None:
                    c["fill_min_edge"] = c["fill_min_edge"] \
                        + c["packet_counter_extra_edge"]
            if c.get("lane") == "kalshi":
                # This pick's own latest safe entry and size, with
                # learning in, saved with it even when an earlier
                # check refuses it -- pick 44's record must show
                # both the prices that disagreed and the time it
                # never had. No fixed cutoff for all picks.
                if c.get("seconds_left") is None:
                    c["timing_error"] = c.get("timing_error") or (
                        "Could not tell how much time this market has "
                        "left, so there was no safe entry to judge; "
                        "unknown means stop.")
                else:
                    timing = dynamic_timing(c)
                    c.update(dynamic_timing=timing,
                             timing_factor=timing["size_factor"],
                             latest_safe_entry_seconds=
                             timing["latest_safe_entry_seconds"])
                    # The final-day gate lives here too, so no
                    # caller can hand the chain a days-long
                    # directional binary around kalshi_candidate.
                    c["timing_error"] = (
                        binary_entry_error(c["seconds_left"])
                        or c.get("timing_error"))
            if c.get("horizon_plan"):
                h = c["horizon_plan"]
                c["strategy_refusal"] = (
                    "Cash: the %s setup move is %.2f%% over its "
                    "%.1f-hour limit (75%% of the measured %.2f%% "
                    "typical move), against %.2f%% in both fees, "
                    "spread, slippage and margin plus a %.2f%% bar. "
                    "It does not clear costs inside its own "
                    "horizon, so no longer hold is borrowed to "
                    "make a fast signal pay."
                    % (c.get("timeframe") or "coin",
                       h["setup_move_pct"],
                       h["horizon_seconds"] / 3600.0,
                       h["typical_move_pct"], h["cost_pct"],
                       (c.get("min_edge") or 0.0) * 100))
            pid = self._write(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
                "group_key,state,price,model_prob,calibrated_prob,edge,"
                "uncertainty,liquidity,numbers) VALUES(?,?,?,?,?,?,'judging',"
                "?,?,?,?,?,?,?)",
                (now, c.get("lane"), c.get("symbol"), c.get("rule"),
                 c.get("side"), c.get("group_key"), c.get("price"),
                 c.get("model_prob"), c.get("calibrated_prob"),
                 c.get("edge"), c.get("uncertainty"), c.get("liquidity"),
                 json.dumps({k: v for k, v in c.items()
                             if k not in ("book",)}, default=str)))
            c["id"] = pid
            made.append(pid)
            # Its own Records Keeper, in the core crew from birth and
            # in this same transaction: no keeper, no pick.
            assign_trade_keeper(self.farm.db, pid, now)

            def gate(role, ok, yes, no, numbers=None):
                self._role(pid, role, "pass" if ok else "refuse",
                           yes if ok else no, numbers, now)
                if not ok:
                    self._write("UPDATE dynamic_picks SET state='refused',"
                                 "reason=? WHERE id=?", (no, pid))
                return bool(ok)

            age = c.get("age_seconds")
            strategy_edge = c.get("strategy_edge", c.get("edge"))
            left = c.get("seconds_left")
            room = max(0.0, summary["cash"] or 0.0)
            checks = [
                ("Coordinator", not self.hive.is_stopped(),
                 "Pick opened under your typed allowance; every role below must pass.",
                 "New trades are stopped by you.",
                 {"allowance": limits.get("allowance"),
                  "bounds_mode": limits.get("bounds_mode"),
                  "alert_delivery": c.get("alert_delivery")}),
                ("Eyes/Data", age is not None
                 and c.get("feeds", 2) >= c.get("feeds_needed", 2)
                 and not c.get("data_error"),
                 "Complete public data in hand.",
                 c.get("data_error") or "Incomplete data; unknown means stop.",
                 {"age_seconds": age, "feeds": c.get("feeds"),
                  "quote_ts": c.get("quote_ts"),
                  "book_ts": c.get("book_ts")}),
                ("Data Check", not c.get("data_check_error")
                 and age is not None and age <= c.get("max_age", DATA_MAX_AGE),
                 c.get("data_check_reason") or
                 "Prices are fresh and agree with each other.",
                 c.get("data_check_error") or
                 "Prices are too old to judge (over %d seconds); "
                 "nothing traded on stale numbers."
                 % c.get("max_age", DATA_MAX_AGE),
                 {"age_seconds": age, "spot_ts": c.get("spot_ts"),
                  "quote_ts": c.get("quote_ts"),
                  "book_ts": c.get("book_ts"),
                  "spot_age_seconds": c.get("spot_age_seconds"),
                  "book_age_seconds": c.get("book_age_seconds"),
                  "book_spot_apart_seconds":
                      c.get("book_spot_apart_seconds"),
                  "quote_ask": c.get("quote_ask"),
                  "book_ask": c.get("book_ask"),
                  "quote_book_diff": c.get("quote_book_diff"),
                  "quote_lag_cents": c.get("quote_lag_cents"),
                  "quote_lag": c.get("quote_lag")}),
                ("Scanner", bool(c.get("scanner_ok", True)),
                 c.get("scanner_reason") or "Scanner found this candidate.",
                 c.get("scanner_reason") or "Scanner gates refused it.", {}),
                ("Market State", c.get("market_state") not in ("DOWNTREND", "UNCLEAR", None),
                 "Market state %s allows this rule." % c.get("market_state"),
                 "Market state %s: cash." % c.get("market_state"),
                 {"volatility": c.get("volatility")}),
                ("Timeframe", not c.get("timeframe_error"),
                 "%s market (%s); its record and lessons stay with "
                 "that length, never mixed with another."
                 % (c.get("timeframe") or "Unnamed-length",
                    c.get("speed") or speed_label(
                        c.get("timeframe_seconds"))),
                 c.get("timeframe_error") or "Unknown timeframe.",
                 {"timeframe": c.get("timeframe"),
                  "timeframe_seconds": c.get("timeframe_seconds"),
                  "asset": c.get("asset"), "series": c.get("series")}),
                ("Analyst/Fair Value", c.get("model_prob") is not None
                 or c.get("edge") is not None,
                 c.get("analyst_reason") or "Fair value measured from recorded data.",
                 c.get("analyst_error") or
                 "No fair-value reading; nothing guessed.",
                 {"model_prob": c.get("model_prob"), "price": c.get("price")}),
                ("Timing/Opportunity", not c.get("timing_error")
                 and (left is None or left > 0),
                 ("Checked on this poll with %d seconds left; every "
                  "poll is judged, no fixed minute and no once-only "
                  "rule. %s" % (left, (c.get("dynamic_timing")
                                       or {}).get("reason", ""))
                  if left is not None else
                  "Checked on this scan; no fixed schedule gates it."),
                 c.get("timing_error") or
                 "This market is already closed; no time to be in it.",
                 {"seconds_left": left,
                  "timeframe": c.get("timeframe"),
                  "dynamic_timing": c.get("dynamic_timing")}),
                ("Strategy", (strategy_edge or -9) >= (c.get("min_edge") or 0),
                 "%s: edge after fees %.2f%% clears its %.2f%% bar."
                 % (c.get("rule"), (strategy_edge or 0) * 100,
                    (c.get("min_edge") or 0) * 100),
                 c.get("strategy_refusal") or
                 "%s: edge after fees %.2f%% is below its %.2f%% bar."
                 % (c.get("rule"), (strategy_edge or 0) * 100,
                    (c.get("min_edge") or 0) * 100),
                 {"edge": c.get("edge"), "strategy_edge": strategy_edge,
                  "calibrated_edge": c.get("calibrated_edge"),
                  "min_edge": c.get("min_edge"),
                  "bar_parts": c.get("bar_parts"),
                  "learning_extra_edge": c.get("learning_extra_edge")}),
                ("Fees/Liquidity", not c.get("liquidity_error")
                 and (c.get("liquidity") or 0) > 0
                 and (c.get("spread") or 0) <= c.get("max_spread", 1.0),
                 c.get("liquidity_reason") or
                 "Real depth $%.2f at passing prices; fees already counted."
                 % (c.get("liquidity") or 0),
                 c.get("liquidity_error") or c.get("liquidity_refusal") or
                 "No real depth at a passing price, or spread too wide.",
                 {"liquidity": c.get("liquidity"), "spread": c.get("spread"),
                  "book_bid": c.get("book_bid"),
                  "book_ask": c.get("book_ask"),
                  "ask_depth_total": c.get("ask_depth_total"),
                  "depth_positive_edge": c.get("depth_positive_edge"),
                  "fee_per": fee_per(c.get("price"))
                  if c.get("calibrated_prob") is not None else c.get("fee_pct")}),
                ("Accuracy/History", not c.get("shadow_only")
                 and not c.get("proof_error")
                 and (c.get("calibrated_edge", c.get("edge")) or -9) > 0,
                 c.get("accuracy_reason") or
                 "History check: %s past graded trades, calibrated edge %.2f%%. %s"
                 % (c.get("evidence_n", 0),
                    (c.get("calibrated_edge", c.get("edge")) or 0) * 100,
                    c.get("learning_reason", "")),
                 c.get("proof_error") or c.get("shadow_only")
                 or c.get("accuracy_refusal") or
                 "Accuracy check kills it: calibrated edge is not above zero "
                 "after fees (%s past graded trades)." % c.get("evidence_n", 0),
                 {"evidence_n": c.get("evidence_n"),
                  "evidence_source": c.get("evidence_source"),
                  "calibration_error": c.get("calibration_error"),
                  "uncertainty": c.get("uncertainty")}),
                ("Portfolio", not c.get("portfolio_error") and room > 0,
                 "$%.2f actual cash. Money already on %s shrinks this "
                 "pick in context; there is no global cap and no daily "
                 "loss stop; each trade carries its own plan."
                 % (room, c.get("group_key")),
                 c.get("portfolio_error") or
                 "No actual cash left for %s, so this stays cash."
                 % c.get("group_key"),
                 {"room": round(room, 2), "cash": summary["cash"],
                  "working": summary["working"],
                  "group": c.get("group_key"),
                  "group_working": groups.get(c.get("group_key"), 0.0)}),
                ("Risk", not c.get("risk_error"),
                 "This trade gets its own loss, pause and profit plan.",
                 c.get("risk_error") or "Risk refused this pick.",
                 {"today": summary["today"], "working": summary["working"],
                  "group": c.get("group_key")}),
            ]
            blocked = None
            for check in checks:
                if blocked:
                    self._role(pid, check[0], "not_reached",
                               "Not reached because %s refused this "
                               "pick. Recorded anyway: the core crew "
                               "is permanent and every role is on "
                               "the record." % blocked,
                               {"blocked_by": blocked,
                                "price": c.get("price"),
                                "edge": c.get("edge"),
                                "evidence_n": c.get("evidence_n"),
                                "timeframe": c.get("timeframe")}, now)
                elif not gate(*check):
                    blocked = check[0]
            if blocked:
                for role in ROLES[len(checks):]:
                    self._role(pid, role, "not_reached",
                               "Not reached because %s refused this "
                               "pick; shadow grading still follows "
                               "it with no money." % blocked,
                               {"blocked_by": blocked,
                                "price": c.get("price"),
                                "edge": c.get("edge"),
                                "evidence_n": c.get("evidence_n")}, now)
            else:
                survivors.append(c)
        self._check_deadline(deadline)
        sized = allocate(
            survivors, limits, open_exposure=summary["cap_working"],
            group_exposure=groups, cash=summary["cash"],
            farm=self.farm, now=now)
        for c in sized:
            self._check_deadline(deadline)
            if c.get("lane") == "coins":
                # Campaign capital, not a binary bet: the engine
                # deploys part of it in real lots, its drawdown
                # stop bounds the plan, and no expected profit is
                # claimed, because completed cycles are not known.
                deploy = c["dollars"] * (c.get("deploy_fraction") or 0.0)
                lots = (1 if c.get("strategy") == "TREND_PULLBACK"
                        else min(c.get("max_lots") or 4,
                                 max(1, int(deploy / 10.0 + 1e-9))))
                why = ("$%.2f of campaign capital, about $%.2f of it "
                       "deployable in %d lot%s at this volatility, "
                       "the rest cash; its own drawdown stop is near "
                       "$%.2f lost. Cost clearance %.2f%% beyond both "
                       "fees, spread, slippage and your margin. Sized "
                       "from your typed money for one coin and what "
                       "was measured (clearance, volume, regime, "
                       "spread, record)%s. No expected profit is "
                       "claimed: how many cycles complete is not "
                       "known."
                       % (c["dollars"], deploy, lots,
                          "" if lots == 1 else "s", c["max_loss"],
                          (c.get("edge") or 0.0) * 100,
                          "; bound by " + ", ".join(c["caps"])
                          if c["caps"] else ""))
                if not c["dollars"]:
                    why = c["sizing"].get("refusal") or (
                        "$0: edge, record, volume or remaining budget "
                        "does not justify a campaign.")
            else:
                why = ("$%.2f (%s contracts), max loss $%.2f, expected %s$%.2f "
                       "after fees. Sized by the sizing worker from "
                       "this family's own measured record, against "
                       "its platform's own cash%s. Not a certain "
                       "safest or most profitable size."
                       % (c["dollars"], c["contracts"] or "-", c["max_loss"],
                          "-" if c["expected"] < 0 else "", abs(c["expected"]),
                          "; bound by " + ", ".join(c["caps"]) if c["caps"] else ""))
                if not c["dollars"]:
                    why = c["sizing"].get("refusal") or (
                        "$0: edge, accuracy, depth or remaining budget does "
                        "not justify any size. " + why)
            self._role(c["id"], "Sizing/Allocator",
                       "pass" if c["dollars"] else "refuse", why,
                       dict(c["sizing"], caps=c["caps"],
                            dollars=c["dollars"], expected=c["expected"],
                            viable_minimum=c.get("viable_minimum")), now)
            plan = self._plan(c, limits) if c["dollars"] else None
            c["plan"] = plan
            if plan:
                why += (" This trade's own plan: get out near $%.2f lost, "
                        "take profit near $%.2f made, pause if prices go "
                        "old or unclear." % (plan["stop_loss_dollars"],
                                             plan["profit_dollars"]))
                self._role(c["id"], "Exit Manager", "pass",
                           "Own exit plan set before entry, and checked "
                           "again while the trade is in: " + why,
                           plan, now)
            self._write(
                "UPDATE dynamic_picks SET state=?,dollars=?,contracts=?,"
                "max_loss=?,expected=?,caps=?,reason=?,plan=?,"
                "monitor_state=? WHERE id=?",
                (execute if c["dollars"] else "refused", c["dollars"],
                 c["contracts"], c["max_loss"], c["expected"],
                 ", ".join(c["caps"]), why,
                 json.dumps(plan) if plan else None,
                 "HOLD" if plan else None, c["id"]))
            if c["dollars"]:
                self._role(c["id"], "Paper Execution", "wait",
                           "Queued fake money only. It was judged on "
                           "this poll's book, but it can only fill on "
                           "the NEXT real book (or campaign update), "
                           "and only after a fresh recheck of time, "
                           "spot, chance, prices and this pick's own "
                           "price tolerance; never an instant "
                           "invented fill, never the old chance alone.",
                           {"decision_book_ts": c.get("book_ts"),
                            "fill_min_edge": c.get("fill_min_edge")}, now)
        for c in sized:
            have = {r["role"] for r in self.farm.q(
                "SELECT role FROM dynamic_roles WHERE pick_id=?",
                (c["id"],))}
            for role in ROLES:
                if role not in have:
                    self._role(
                        c["id"], role, "not_reached",
                        "Not reached yet: %s." % (
                            "sizing refused it, shadow grading "
                            "still follows it" if not c["dollars"]
                            else "the trade is not finished, so "
                            "grading and memory come when it is"),
                        {"dollars": c["dollars"],
                         "price": c.get("price"),
                         "edge": c.get("edge")}, now)
        # Every trade's keeper holds its complete record so far and
        # the main keeper indexes it, inside this same transaction.
        for pid in made:
            sync_trade_record(self.farm.db, pid, now)
        return sized

    # -- Kalshi lane ------------------------------------------------------
    def _band_apply(self, model, calibrated, side, seconds_left, now,
                    price=None):
        """Band calibration from learning.py: the graded record in
        this chance's own probability band corrects the probability
        itself -- not only a bar or a size.  Small samples move it
        a little and only downward; a real pattern moves it a lot.
        Steering (accuracy.band_verdict, inside the band dict):
        where the model's calls in this band have run at/below
        the price over a real graded record, the chance is pulled
        all the way TO the price -- the gap is no edge -- never
        merely blended toward it."""
        try:
            # The Kalshi ANALYZER team applies the history crew's
            # band correction; the picker never reads learning
            # directly (role separation, architecture.py).
            from .architecture import AnalyzerTeam
            band = AnalyzerTeam(self.farm, "kalshi", ensure=False).calibrate(
                model, price=price, side=side,
                seconds_left=seconds_left, now=now)
        except Exception:
            return calibrated, None

        def capped(out):
            # The packet worker's negative evidence is a fact
            # applied, not a hint the own-record blend may
            # outvote (packet_learning.py): where it corrected
            # this band's chance -- or a counter proven on
            # held-out record stands the cell down -- the
            # picker's number may not sit above the corrected
            # one.  That includes the case the blend below
            # never runs because the lane's own graded record
            # is still empty (band n = 0): before this cap the
            # corrected chance was discarded there and the
            # pick went out at the uncorrected number.  One
            # direction only, by construction: the cap can
            # take confidence away, never add it.
            if out is not None and band \
                    and band.get("prob") is not None \
                    and (band.get("packet_negative")
                         or (band.get("packet_counter") or {})
                         .get("kind") == "stand_down"):
                return round(max(0.01, min(0.99, min(
                    float(out), float(band["prob"])))), 6)
            return out

        if not band or not band.get("n") or calibrated is None:
            steering = (band or {}).get("steering") or {}
            if steering.get("verdict") == "pulled" \
                    and price is not None:
                return capped(round(max(0.01, min(0.99,
                                            float(price))),
                                    6)), band
            return capped(calibrated), band
        steering = band.get("steering") or {}
        if steering.get("verdict") == "pulled" and price is not None:
            return capped(round(max(0.01, min(0.99,
                                        float(price))), 6)), band
        n = band["n"]
        markets = band.get("markets") or n
        if band["prob"] > calibrated and markets < 100:
            # Under 100 independent markets a correction may only
            # take confidence away, never manufacture it (#409).
            return capped(calibrated), band
        w = min(0.75, n / (n + 10.0))
        out = calibrated + w * (band["prob"] - calibrated)
        return capped(round(max(0.01, min(0.99, out)), 6)), band

    def _calibration(self, rule, model, price, now=None, asset="BTC",
                     timeframe=None, side="yes", seconds_left=None):
        """Calibrated chance, uncertainty, sample, error, source.

        your own settled live record and that length's
        downloaded history together, when they have enough chances
        for this market at this length and time left, and a longer
        market never borrows the 15-minute record. Cached in
        trading against the settled record; the downloaded chances
        were precomputed at download time, so a fresh minute
        process reads cheap rows and never replays history to judge
        one pick. Too few chances falls back to what was here:
        the named setups' history is BTC 15-minute only, so it is
        read only for that market, and a rule with no setup of its
        own (the Dynamic swarm) pools every setup's graded trades,
        exact duplicates dropped; different entry minutes of one
        window stay, and are correlated evidence, not independent
        proof. No history at all means a declared 8 percent
        uncertainty and a small size, not a silent ban. Trades that
        closed after now are never read."""
        if timeframe and model is not None:
            live = self.hive.calibrated_probability(
                model, side=side, market=asset or "BTC",
                timeframe=timeframe, seconds_left=seconds_left,
                now=now, include_history=False,
                same_timeframe_only=True)
            if live.get("n"):
                error = live.get("error") or 0.0
                cal, band = self._band_apply(
                    model, live["calibrated_prob"], side,
                    seconds_left, now, price=price)
                live["calibrated_prob"] = cal
                self._last_calibration = {
                    "past_similar_win_rate": None,
                    "markets": live.get("markets"),
                    "band_calibration": band,
                    "rows": live.get("rows")}
                return (live["calibrated_prob"], live["uncertainty"],
                        live["n"],
                        round(error if side == "yes" else -error, 4),
                        live["source"])
        trades, source = [], "no past graded trades for this market yet"
        if str(asset or "BTC").upper() == "BTC" \
                and timeframe in (None, "15m"):
            evidence = self.hive.setup_evidence() or {}
            if (evidence.get(rule) or {}).get("trades"):
                trades = evidence[rule]["trades"]
                source = "%s graded history" % rule
            else:
                seen = set()
                for setup in evidence.values():
                    for t in (setup or {}).get("trades") or []:
                        key = (t.get("ticker"), t.get("decision_ts"),
                               t.get("side"))
                        if key[0] and key in seen:
                            continue
                        seen.add(key); trades.append(t)
                if trades:
                    source = "all named setups pooled (BTC 15m)"
        if now is not None:
            trades = [t for t in trades
                      if not t.get("close_ts") or t["close_ts"] <= now]
        by_market = {}
        for t in trades:
            by_market[t.get("ticker") or id(t)] = t
        trades = list(by_market.values())
        n = len(trades)
        self._last_calibration = {
            "past_similar_win_rate": None,
            "markets": n, "rows": n}
        error = (sum(t["chance"] for t in trades) / n
                 - sum(t["won"] for t in trades) / n) if n else 0.0
        calibrated = max(0.01, min(0.99, model - error * n / (n + 50.0)))
        if n < 100:
            # One trade a market above, so n is markets: under 100
            # independent markets a mean-error correction may only
            # take confidence away, never manufacture edge (#409).
            calibrated = min(calibrated, model)
        uncertainty = 0.08 if not n else min(0.15, math.sqrt(
            calibrated * (1 - calibrated) / (n + 25)) + abs(error) / 2)
        calibrated, band = self._band_apply(model, calibrated, side,
                                            seconds_left, now,
                                            price=price)
        self._last_calibration["band_calibration"] = band
        return (calibrated, round(uncertainty, 4), n, round(error, 4),
                source)

    @staticmethod
    def _feeds(snap, asset="BTC"):
        if snap.get("feeds") is not None:
            return int(snap["feeds"]), int(snap.get("feeds_needed") or 1)
        known = [k for k in ("coinbase", "kraken", "bitstamp")
                 if snap.get(k)]
        if known or str(asset or "").upper() == "BTC":
            return len(known), 2
        return (1 if snap.get("standin") or snap.get("price") else 0), 1

    def _book_spot_check(self, snap, window, book, now, max_age,
                         max_apart, side=None, asset="BTC"):
        """The one data check entry, fill recheck and open monitor
        all share: the real order book and fresh spot, nothing else.

        The snapshot's time is when the Bitcoin feeds were fetched
        (the poll's start, or a spot refresh right before a
        priority or scout book); the book carries its own receipt
        time; the shown quote in Kalshi's markets reply is a third,
        lagging thing, recorded with its own time when known and
        never traded on. So a quote that lagged the book by any
        number of cents is named in the record and ignored, while
        everything that could make the BOOK or the SPOT wrong still
        refuses: missing data or times, another market's snapshot
        or book, too few feeds, a feed whose own timestamp is old,
        spot or book over the age limit, spot and book too far
        apart in time, and a book that crosses itself. An empty
        side is the caller's own check, in its own words.

        Returns (problems, seen): every problem, not the first,
        and the numbers the record keeps either way.
        """
        snap, window, book = snap or {}, window or {}, book or {}
        problems = []
        spot_ts = snap.get("ts")
        quote_ts = snap.get("quote_ts") or spot_ts
        book_ts = book.get("receipt_ts")
        feeds, needed = self._feeds(snap, asset) if snap else (0, 1)
        # Each feed's own clock, where it carries one: the oldest
        # priced feed is how old the spot really is, because the
        # stand-in is a median that feed helped make.
        feed_refs, old_feeds = [], []
        try:
            readings = json.loads(snap.get("feeds_json") or "[]")
        except Exception:
            readings = []
        for r in readings if isinstance(readings, list) else []:
            if not isinstance(r, dict) or not r.get("price") \
                    or r.get("error"):
                continue
            ref = r.get("source_ts") or r.get("fetched_ts")
            if ref:
                feed_refs.append(float(ref))
                if now - float(ref) > max_age:
                    old_feeds.append((r.get("name") or "a feed",
                                      round(now - float(ref), 1)))
        effective = spot_ts
        if feed_refs:
            effective = min([x for x in (spot_ts, min(feed_refs))
                             if x is not None], default=None)
        asks = book_asks(book, side) if side and book else []
        bids = sorted(book.get(side) or [], reverse=True) \
            if side and book else []
        ask = asks[0][0] if asks else None
        bid = bids[0][0] if bids else None
        quote_ask = snap.get(side + "_ask") if side else None
        diff = (round(abs(quote_ask - ask), 6)
                if quote_ask and ask is not None else None)
        lag = None
        if diff is not None and diff > QUOTE_BOOK_MAX_DIFF:
            lag = ("the shown quote lagged the real book by %.1f "
                   "cents (quote %.1f, book %.1f), so the quote was "
                   "not used -- the real book is the truth"
                   % (diff * 100, quote_ask * 100, ask * 100))
        if not snap:
            problems.append("no fresh spot snapshot came with this "
                            "book, so the chance could not be rechecked")
        else:
            if snap.get("ticker") and window.get("ticker") \
                    and snap["ticker"] != window["ticker"]:
                problems.append("the snapshot is for another market "
                                "(%s, not %s)" % (snap["ticker"],
                                                  window["ticker"]))
            if not (snap.get("standin") or snap.get("price")):
                problems.append("the snapshot carries no Bitcoin price")
            if feeds < needed:
                problems.append("only %d of %d price feeds are in"
                                % (feeds, needed))
            for name, age in old_feeds:
                problems.append("the %s price feed is %.0f seconds old"
                                % (name, age))
            if spot_ts is None:
                problems.append("the snapshot carries no time")
        if not book:
            problems.append("no order book came with this check")
        else:
            if book.get("ticker") and window.get("ticker") \
                    and book["ticker"] != window["ticker"]:
                problems.append("the book is for another market "
                                "(%s, not %s)" % (book["ticker"],
                                                  window["ticker"]))
            if book_ts is None:
                problems.append("the book carries no time, so its age "
                                "is unknown")
            if bid is not None and ask is not None and bid >= ask:
                problems.append("the book crosses itself (buyers at "
                                "%.1f cents, sellers at %.1f)"
                                % (bid * 100, ask * 100))
        if effective is not None and now - effective > max_age:
            problems.append("the Bitcoin price is over %.0f seconds "
                            "old (%.0f seconds -- stale for this pick)"
                            % (max_age, now - effective))
        if book_ts is not None and now - book_ts > max_age:
            problems.append("the real book is over %.0f seconds old "
                            "(%.0f seconds -- stale for this pick)"
                            % (max_age, now - book_ts))
        apart = (abs(book_ts - effective)
                 if book_ts is not None and effective is not None
                 else None)
        if apart is not None and apart > max_apart:
            problems.append("the Bitcoin price and the real book are "
                            "%.0f seconds apart (over %.0f), so they "
                            "are not one moment" % (apart, max_apart))
        seen = {"spot_ts": spot_ts, "spot_effective_ts": effective,
                "quote_ts": quote_ts, "book_ts": book_ts,
                "spot_age_seconds": None if effective is None else
                round(now - effective, 1),
                "book_age_seconds": None if book_ts is None else
                round(now - book_ts, 1),
                "book_spot_apart_seconds": None if apart is None else
                round(apart, 1),
                "feeds": feeds, "feeds_needed": needed,
                "old_feeds": old_feeds, "quote_ask": quote_ask,
                "book_ask": ask, "book_bid": bid,
                "quote_book_diff": diff,
                "quote_lag_cents": None if diff is None else
                round(diff * 100, 1),
                "quote_lag": lag}
        return problems, seen

    def _poll_cadence(self, snap, window, now, passed=None):
        """How often checks for this market really land, and drift.

        A passed pace wins; otherwise the recent saved snapshot
        timestamps for this same ticker (live 15-minute or scout),
        this poll included -- so the 2-minute fast lane and the
        5-minute scout are never judged as a 1-minute poll once
        they have a record. No record yet means the default check
        pace with a generous drift, said plainly, never a guess
        dressed as a measurement."""
        snap = snap or {}
        if passed is None:
            passed = snap.get("poll_cadence_seconds") \
                or snap.get("poll_seconds")
            if passed is not None and snap.get("poll_drift_seconds") \
                    is not None:
                passed = {"poll_cadence_seconds": passed,
                          "poll_drift_seconds":
                          snap["poll_drift_seconds"]}
        if passed is not None:
            if isinstance(passed, dict):
                cadence = passed.get("poll_cadence_seconds") \
                    or passed.get("cadence") or POLL_SECONDS
                drift = passed.get("poll_drift_seconds",
                                   passed.get("drift"))
            elif isinstance(passed, (tuple, list)):
                cadence = passed[0]
                drift = passed[1] if len(passed) > 1 else None
            else:
                cadence, drift = passed, None
            return {"poll_cadence_seconds": float(cadence),
                    "poll_drift_seconds": drift,
                    "poll_cadence_source":
                        (passed.get("poll_cadence_source")
                         or "passed check pace")
                        if isinstance(passed, dict) else
                        "passed check pace"}
        stamps = []
        ticker = (window or {}).get("ticker") or snap.get("ticker")
        if ticker:
            tables = {r["name"] for r in self.farm.q(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table, where in (("kalshi_snapshots",
                                  " AND source='live'"),
                                 ("scout_snapshots", "")):
                if table in tables:
                    stamps += [r["ts"] for r in self.farm.q(
                        "SELECT ts FROM %s WHERE ticker=? AND ts<=?%s "
                        "ORDER BY ts DESC LIMIT 8" % (table, where),
                        (ticker, now))]
        if snap.get("ts") is not None:
            stamps.append(snap["ts"])
        stamps = sorted({float(x) for x in stamps if x is not None})
        duration = ((window or {}).get("close_ts") or 0) - \
            ((window or {}).get("open_ts") or 0)
        # A pause is not a cadence: gaps over half the market (or
        # ten minutes) heal out at once instead of poisoning the
        # lane until they age away.
        ceiling = min(600.0, duration / 2.0) if duration else 600.0
        gaps = [b - a for a, b in zip(stamps, stamps[1:])
                if 5.0 <= b - a <= max(120.0, ceiling)][-6:]
        if not gaps:
            return {"poll_cadence_seconds": float(POLL_SECONDS),
                    "poll_drift_seconds": max(5.0, 0.25 * POLL_SECONDS),
                    "poll_cadence_source": "default check pace, no "
                    "saved checks for this market yet"}
        ordered = sorted(gaps)
        cadence = ordered[len(ordered) // 2] if len(ordered) % 2 else \
            (ordered[len(ordered) // 2 - 1]
             + ordered[len(ordered) // 2]) / 2.0
        return {"poll_cadence_seconds": round(cadence, 1),
                "poll_drift_seconds": round(max(
                    0.05 * cadence, max(gaps) - cadence), 1),
                "poll_cadence_source": "measured from %d saved "
                "checks for this market" % (len(gaps) + 1)}

    def _resolve_model(self, snap, window, asset="BTC", model=None):
        """A supplied model may be a dict, a plain chance, or a
        callable(snap, window). With none supplied only BTC has a
        built-in model; another coin never borrows BTC numbers."""
        if callable(model):
            model = model(snap, window)
        if isinstance(model, (int, float)):
            return {"prob": float(model)}
        if isinstance(model, dict):
            return model
        if str(asset or "BTC").upper() != "BTC":
            return {"prob": None, "why": "No model was supplied for %s; "
                    "BTC numbers are never borrowed." % asset}
        return self.hive.model_view(snap, window) if snap else \
            {"prob": None, "why": "No snapshot."}

    def kalshi_candidate(self, snap, window, book, now=None, asset="BTC",
                         timeframe=None, series=None, model=None,
                         poll_cadence=None):
        """One Dynamic swarm candidate, or None.

        Judged every poll -- no fixed minute, no once-per-window
        rule -- and judged on the SAME fresh order book throughout:
        the side, the ask it would pay, the bid it could sell to,
        the spread, the depth at prices that still clear the bar,
        and fill eligibility all come from this book, never from a
        quote that may be minutes away from it. The book is the
        truth: a shown quote that lagged it -- by 4 cents or by
        96, both seen live -- is named in the record and never
        kills the pick by itself, because no gate trades on the
        quote. Data Check refuses only what could make the book
        or the spot wrong: stale, too far apart in time, an old
        feed, crossed, empty, or another market's data (see
        _book_spot_check, shared with the fill recheck and the
        open monitor). Pick 44 still dies, on time; pick 11 on
        the book's own price. A $0 depth always
        carries the book's real totals beside it, never a mystery.

        Returns None only when there is nothing to judge (no
        snapshot or market) or the same symbol and side is already
        pending or open, so an open trade is monitored instead of
        spamming a duplicate refusal every poll. Named rules stay
        available in rules(); they are no longer the only gate.
        Execution is still the next book, honestly.
        """
        if not snap or not window or not window.get("ticker"):
            return None
        now = time.time() if now is None else now
        asset = str(asset or "BTC").upper()
        wrong_book = bool(book and book.get("ticker")
                          and book["ticker"] != window["ticker"])
        # The snapshot's time is the spot fetch, not the quote:
        # feeds are fetched first, then the markets reply, then
        # the book, each seconds apart. The quote's own receipt
        # rides along when the caller knows it.
        spot_ts = snap.get("ts") if snap.get("ts") is not None else now
        quote_ts = snap.get("quote_ts") or spot_ts
        book_ts = (book or {}).get("receipt_ts")
        # A decision cannot predate the data it read: a poll that
        # started before its book arrived is judged at the book.
        now = max(now, spot_ts, book_ts or now)
        series = series or window.get("series") \
            or window.get("series_ticker") or window.get("event_ticker")
        duration = (window["close_ts"] - window["open_ts"]
                    if window.get("close_ts") and window.get("open_ts")
                    else None)
        tf, tf_seconds = timeframe_info(timeframe, duration)
        if not tf and "15M" in str(series or window["ticker"]).upper():
            tf, tf_seconds = timeframe_info("15m")
        seconds_left = (window["close_ts"] - now
                        if window.get("close_ts")
                        else snap.get("seconds_left"))
        view = self._resolve_model(snap, window, asset, model)
        prob, feeds = view.get("prob"), self._feeds(snap, asset)
        _ok, _why, _proof = paper_capital_verdict(
            self.farm, kalshi_variant_id(asset, tf), "kalshi", tf)
        base = {
            "lane": "kalshi", "symbol": window["ticker"],
            "strategy_variant_id": kalshi_variant_id(asset, tf),
            "rule": MAIN_RULE, "asset": asset, "series": series,
            "evidence_class": _proof.get("evidence_class"),
            "proof": _proof,
            "timeframe": tf, "timeframe_seconds": tf_seconds,
            "speed": speed_label(tf_seconds),
            "timeframe_error": None if tf else
            "Could not tell how long this market runs (no open and "
            "close, no length given), so it was not judged as another "
            "length's trade.",
            "seconds_left": seconds_left,
            "timing_error": binary_entry_error(seconds_left),
            "spot_ts": spot_ts, "quote_ts": quote_ts,
            "book_ts": book_ts,
            "decision_book_id": (book or {}).get("id"),
            "age_seconds": max(now - spot_ts,
                               now - book_ts if book_ts else 0.0),
            "max_age": DATA_MAX_AGE, "feeds": feeds[0],
            "feeds_needed": feeds[1],
            "market_state": "%s window" % (tf or "unknown-length"),
            "analyst_error": view.get("why") or None,
            "volatility": view.get("vol"),
            "spot": snap.get("standin") or snap.get("price"),
            "target": window.get("target"),
            "close_ts": window.get("close_ts"),
            **self._poll_cadence(snap, window, now, poll_cadence)}
        # ANALYTICS layer (analytics.py): features computed from
        # the big recorded data and recorded themselves, plus the
        # fitted model's standing.  The crew below consumes these
        # recorded outputs, not a formula hidden in a stage label.
        # The Kalshi ANALYZER team computes the features and the
        # fitted model's prediction; the picker consumes them.
        from .architecture import AnalyzerTeam
        base["analytics"], base["prediction"] = AnalyzerTeam(
            self.farm, "kalshi", ensure=False).analytics(
                snap, window, book, seconds_left, now)
        if not book or wrong_book:
            return dict(base, side="yes",
                        group_key="kalshi-%s-yes" % asset.lower(),
                        price=None, model_prob=prob, calibrated_prob=None,
                        edge=None, min_edge=0.0, liquidity=0.0,
                        data_error="The book that arrived is for "
                        "another market (%s, not %s), so there was no "
                        "real price for this one; unknown means stop."
                        % (book.get("ticker"), window["ticker"])
                        if wrong_book else
                        "No order book this check, so there "
                        "was no real price to judge; unknown means stop.")
        sides = []
        for side in ("yes", "no"):
            asks = book_asks(book, side)
            bids = sorted(book.get(side) or [], reverse=True)
            if not asks:
                continue
            ask, bid = asks[0][0], (bids[0][0] if bids else None)
            spread = round(ask - bid, 6) if bid is not None else None
            p = None if prob is None else (prob if side == "yes"
                                          else 1 - prob)
            calibrated = uncertainty = error = None
            n, source = 0, None
            if p is not None:
                calibrated, uncertainty, n, error, source = \
                    self._calibration(MAIN_RULE, p, ask, now, asset, tf,
                                      side=side,
                                      seconds_left=seconds_left)
                # The fitted prediction model only moves the
                # chance when it actually beat the market price
                # out-of-sample; otherwise the market anchor
                # stands and the pick's numbers say so.
                _pred = base.get("prediction") or {}
                if _pred.get("beats_market") \
                        and _pred.get("prob_up") is not None:
                    _side_prob = _pred["prob_up"] if side == "yes" \
                        else 1 - _pred["prob_up"]
                    _w = min(0.5, (_pred.get("test_n") or 0)
                             / ((_pred.get("test_n") or 0) + 200.0))
                    calibrated = round(max(0.01, min(0.99,
                        calibrated + _w * (_side_prob - calibrated))), 6)
            details = dict(getattr(self, "_last_calibration", {})
                           or {})
            before_shrink = calibrated
            # Market-anchored probability actually used (ev.py).
            # No separate dynamic bar or learning extra on top:
            # caution lives in the shrink, once. Exit reserve:
            # half the trades plausibly sell early, paying spread
            # and a second fee.
            used, weight = ev_mod.p_used(calibrated, ask, base.get("evidence_class"), n)
            shrink = round(1.0 - weight, 4)
            haircut = realistic_fill_haircut(
                spread, uncertainty, seconds_left, tf_seconds)
            exit_reserve = round(0.5 * (abs(spread or 0.0) / 2
                                        + fee_per(ask)), 6)
            haircut = round(haircut + exit_reserve, 6)
            positive = sum(q * pr for pr, q in asks
                           if used is not None
                           and used - pr - fee_per(pr) > 0)
            bar, parts = 0.0, {"p_used": used, "model_weight": weight,
                               "exit_reserve": exit_reserve,
                               "basis": "p_used over ask, exact fee, "
                                        "haircut and exit reserve"}
            parts["fill_haircut"] = haircut
            edge = None if p is None else p - ask - fee_per(ask)
            calibrated_edge = None if used is None else \
                used - ask - fee_per(ask) - haircut
            # All-data evidence per side BEFORE choosing a side:
            # evaluate-only would keep picking the inflated
            # longshot and merely refuse it (audit, 2026-12-17).
            try:
                from .architecture import AnalyzerTeam
                wide = AnalyzerTeam(self.farm, "kalshi",
                                    ensure=False).wide_adjustment({
                    "lane": "kalshi", "symbol": window.get("ticker"),
                    "side": side, "price": ask, "spread": spread,
                    "seconds_left": seconds_left}, now)
            except Exception:
                wide = {"extra_edge": 0.0, "factor": 1.0, "notes": []}
            sides.append({
                "side_learning": wide,
                "side": side, "asks": asks, "ask": ask, "bid": bid,
                "spread": spread, "model_prob": p,
                "calibrated_prob": calibrated, "uncertainty": uncertainty,
                "evidence_n": n, "calibration_error": error,
                "evidence_source": source, "edge": edge,
                "calibrated_edge": calibrated_edge, "bar": bar,
                "bar_parts": parts,
                "liquidity": round(sum(
                    q * pr for pr, q in asks if used is not None
                    and used - pr - fee_per(pr) - haircut > 0), 2),
                "p_used": used, "model_weight": weight,
                "calibrated_before_market_shrink": before_shrink,
                "market_shrink": shrink, "fill_haircut": haircut,
                "past_similar_win_rate":
                    details.get("past_similar_win_rate"),
                "band_calibration": details.get("band_calibration"),
                "analytics": base.get("analytics"),
                "prediction": base.get("prediction"),
                "evidence_markets": details.get("markets"),
                "depth_positive_edge": round(positive, 2),
                "ask_depth_total": round(sum(q * pr for pr, q in asks), 2),
                "score": -9.0 if calibrated_edge is None
                else calibrated_edge - bar - wide["extra_edge"]})
        if not sides:
            return dict(base, side="yes",
                        group_key="kalshi-%s-yes" % asset.lower(),
                        price=None, model_prob=prob, calibrated_prob=None,
                        edge=None, min_edge=0.0, liquidity=0.0,
                        data_error="The book has nothing for sale on "
                        "either side this check; unknown means stop.")
        # Best side by calibrated edge over its own bar, from the
        # book alone, never quietly swapped for the other side.
        s = max(sides, key=lambda x: x["score"])
        if self.farm.one(
                "SELECT id FROM dynamic_picks WHERE lane='kalshi' "
                "AND symbol=? AND side=? AND state IN ('pending','open')",
                (window["ticker"], s["side"])):
            return None
        problems, seen = self._book_spot_check(
            snap, window, book, now, DATA_MAX_AGE, DATA_MAX_APART,
            side=s["side"], asset=asset)
        quote_ask, diff = seen["quote_ask"], seen["quote_book_diff"]
        liquidity_error = None
        if s["bid"] is None:
            liquidity_error = ("Nobody is buying this side, so there "
                               "would be no way out; $%.2f is for sale "
                               "but it was not taken."
                               % s["ask_depth_total"])
        elif s["spread"] is not None and s["spread"] > 0.25:
            liquidity_error = ("The gap between buyers (%.0f cents) "
                               "and sellers (%.0f cents) is too wide "
                               "to trade honestly."
                               % (s["bid"] * 100, s["ask"] * 100))
        return dict(base, **{
            "side": s["side"],
            "group_key": "kalshi-%s-%s" % (asset.lower(), s["side"]),
            "price": s["ask"], "book_ask": s["ask"], "book_bid": s["bid"],
            "quote_ask": quote_ask, "quote_book_diff": diff,
            "model_prob": s["model_prob"],
            "calibrated_prob": s["calibrated_prob"],
            "edge": s["edge"], "calibrated_edge": s["calibrated_edge"],
            # Strategy judges the calibrated edge, not the raw model.
            "strategy_edge": s["calibrated_edge"],
            "min_edge": s["bar"], "fill_min_edge": s["bar"],
            "bar_parts": s["bar_parts"],
            "uncertainty": s["uncertainty"], "evidence_n": s["evidence_n"],
            "evidence_source": s["evidence_source"],
            "calibration_error": s["calibration_error"],
            "calibrated_before_market_shrink":
                s.get("calibrated_before_market_shrink"),
            "market_shrink": s.get("market_shrink"),
            "p_used": s.get("p_used"),
            "model_weight": s.get("model_weight"),
            "fill_haircut": s.get("fill_haircut"),
            "market_prob": s["ask"],
            "past_similar_win_rate": s.get("past_similar_win_rate"),
            "band_calibration": s.get("band_calibration"),
            "analytics": s.get("analytics"),
            "prediction": s.get("prediction"),
            "evidence_markets": s.get("evidence_markets"),
            "lane_proven": bool(s["evidence_n"]),
            "unproven_label": ("5-minute lane unproven: no graded "
                               "record of its own yet"
                               if tf == "5m" and not s["evidence_n"]
                               else None),
            # No calibration record yet is unproven, not banned:
            # the declared 8% uncertainty, market shrink, edge
            # bar and 75% paper size are the price, and the trade
            # itself builds the record.
            "shadow_only": None,
            "evidence_factor": (0.75 if tf and tf != "15m"
                                and not s["evidence_n"] else None),
            "evidence_note": (
                "Unproven %s lane: no graded calibration record "
                "yet (evidence 0), so uncertainty is declared, "
                "the chance is shrunk to the market and paper "
                "size is cut; every real gate still applies." % tf
                if tf and tf != "15m" and not s["evidence_n"]
                else None),
            "expected_dollars_per_day": None,
            "pick_numbers_plain": (
                "Model %s, market %.1f%%, "
                "after market shrink and a %.1f-point fill haircut."
                % ("unknown" if s["model_prob"] is None else
                   "%.1f%%" % (s["model_prob"] * 100), s["ask"] * 100,
                   (s.get("fill_haircut") or 0) * 100)),
            "liquidity": s["liquidity"], "spread": s["spread"],
            "max_spread": 0.25,
            "ask_depth_total": s["ask_depth_total"],
            "depth_positive_edge": s["depth_positive_edge"],
            "book_asks": s["asks"][:10],
            "liquidity_error": liquidity_error,
            "liquidity_reason":
                "Real depth $%.2f at book prices that still clear the "
                "bar ($%.2f for sale in all, best buyer %s); fees "
                "already counted."
                % (s["liquidity"], s["ask_depth_total"],
                   "none" if s["bid"] is None
                   else "%.1f cents" % (s["bid"] * 100)),
            "liquidity_refusal":
                "The book has $%.2f for sale, but none of it at a "
                "price that still clears the bar after fees."
                % s["ask_depth_total"],
            "spot_effective_ts": seen["spot_effective_ts"],
            "spot_age_seconds": seen["spot_age_seconds"],
            "book_age_seconds": seen["book_age_seconds"],
            "book_spot_apart_seconds":
                seen["book_spot_apart_seconds"],
            "quote_lag_cents": seen["quote_lag_cents"],
            "quote_lag": seen["quote_lag"],
            "age_seconds": max(
                [x for x in (seen["spot_age_seconds"],
                             seen["book_age_seconds"])
                 if x is not None], default=base["age_seconds"]),
            "data_check_error":
                ("Paused: the real book or the Bitcoin price cannot "
                 "be trusted -- " + "; ".join(problems)
                 + ". Nothing was judged on stale or mismatched "
                 "numbers." if problems else None),
            "data_check_reason":
                ("Real book and Bitcoin price are fresh and %.0f "
                 "seconds apart; %s; judged on the book's real "
                 "%.1f-cent ask."
                 % (seen["book_spot_apart_seconds"] or 0,
                    seen["quote_lag"] or
                    ("the shown quote agrees within %.1f cents"
                     % (diff * 100) if diff is not None else
                     "no shown quote ask to lag behind it"),
                    s["ask"] * 100)),
            "analyst_reason": None if s["model_prob"] is None else
            "Model chance %.1f%%, calibrated %.1f%%, against the "
            "book's %.1f cents; volatility from recorded snapshots."
            % (s["model_prob"] * 100, (s["calibrated_prob"] or 0) * 100,
               s["ask"] * 100),
            "data_error": None})

    def kalshi_candidates(self, result, now):
        """The recorder's own poll: the one Dynamic swarm candidate,
        as a list for the callers that already expect one."""
        c = self.kalshi_candidate(result.snapshot, result.market,
                                  result.orderbook, now)
        return [c] if c else []

    def _fill_recheck(self, r, snap, window, book, now, asset="BTC",
                      timeframe=None, model=None, poll_cadence=None):
        """Everything judged again fresh before a pending pick may
        fill: time left against this pick's own dynamic numbers,
        spot and model chance, calibration, the same book-and-spot
        data check as entry (a lagging shown quote is named, never
        a veto), spread and buyers, and how far the ask moved
        from the deal that was judged. Pick 44 filled on the old
        chance alone, at 0.1 cents with about 11 seconds left;
        any one of these checks would have cancelled it, and all
        of them are recorded, not just the first."""
        numbers, problems = _numbers(r), []
        plan = json.loads(r["plan"] or "{}")
        saved_timing = plan.get("dynamic_timing") \
            or numbers.get("dynamic_timing") or {}
        asks = book_asks(book, r["side"])
        bids = sorted(book.get(r["side"]) or [], reverse=True)
        ask = asks[0][0] if asks else None
        bid = bids[0][0] if bids else None
        spread = round(ask - bid, 6) if ask is not None \
            and bid is not None else None
        close = (window or {}).get("close_ts") or numbers.get("close_ts")
        seconds = close - now if close else (snap or {}).get("seconds_left")
        max_age = plan.get("pause_age_seconds") \
            or saved_timing.get("pause_age_seconds") or DATA_MAX_AGE
        max_apart = plan.get("pause_apart_seconds") \
            or saved_timing.get("pause_apart_seconds") or DATA_MAX_APART
        problems, data = self._book_spot_check(
            snap, window, book, now, max_age, max_apart,
            side=r["side"], asset=numbers.get("asset") or asset)
        # What kind of failure each problem is, beside its words:
        # only a pick cancelled because the price or the chance
        # moved -- fresh, trusted data, time still in hand -- may
        # be judged again at once on this same book. Stale data,
        # a dead book or no time left never earns that.
        kinds = ["data"] * len(problems)

        def fail(kind, text):
            problems.append(text); kinds.append(kind)
        book_ts, quote_ts = data["book_ts"], data["quote_ts"]
        quote_ask, diff = data["quote_ask"], data["quote_book_diff"]
        if not asks:
            fail("book", "the book has nothing for sale on this side")
        elif bid is None:
            fail("book", "nobody is buying this side, so there "
                            "would be no way out")
        # No fixed spread ban: executable exit vs own stop below.
        view = self._resolve_model(snap, window,
                                   numbers.get("asset") or asset,
                                   model) if snap else {}
        prob = view.get("prob")
        p = None if prob is None else (prob if r["side"] == "yes"
                                       else 1 - prob)
        tf_seconds = numbers.get("timeframe_seconds") or (
            window["close_ts"] - window["open_ts"]
            if window and window.get("close_ts")
            and window.get("open_ts") else None)
        calibrated = uncertainty = bar = edge = timing = None
        evidence, liquidity = 0, 0.0
        if snap and p is None:
            fail("data", view.get("why") or
                            "the model gives no fresh chance")
        if p is not None and ask is not None:
            calibrated, uncertainty, evidence, _err, _src = \
                self._calibration(r["rule"], p, ask, now,
                                  numbers.get("asset") or asset,
                                  _row_timeframe(r) or timeframe,
                                  side=r["side"], seconds_left=seconds)
            positive = sum(q * pr for pr, q in asks
                           if calibrated - pr - fee_per(pr) > 0)
            # The bar this pick was judged under, learning included.
            # Dropping it to 0 at fill let a refused-at-entry deal buy.
            bar = numbers.get("fill_min_edge")
            if bar is None:
                bar = numbers.get("min_edge") or 0.0
            bar = float(bar)
            calibrated, _weight = ev_mod.p_used(
                calibrated, ask, numbers.get("evidence_class"), evidence)
            edge = calibrated - ask - fee_per(ask) \
                - realistic_fill_haircut(spread, uncertainty, seconds,
                                         tf_seconds) \
                - 0.5 * (abs(spread or 0.0) / 2 + fee_per(ask))
            liquidity = round(sum(
                q * pr for pr, q in asks
                if calibrated - pr - fee_per(pr) >= bar - 1e-12), 2)
            if edge < bar - 1e-12:
                fail("chance", 
                    "the fresh chance is %.1f%% against %.1f cents, "
                    "%.2f%% after fees, under its %.2f%% bar"
                    % (calibrated * 100, ask * 100, edge * 100,
                       bar * 100))
            if plan.get("stop_chance") \
                    and calibrated <= plan["stop_chance"]:
                fail("chance", 
                    "the fresh chance %.1f%% is at or under this "
                    "trade's own stop chance %.1f%%"
                    % (calibrated * 100, plan["stop_chance"] * 100))
        if ask is not None and plan.get("stop_loss_dollars"):
            qty = float(r.get("contracts") or 0) or int(
                (r.get("dollars") or 0) / (ask + fee_per(ask)))
            if qty:
                cost = qty * ask + taker_fee(qty, ask)
                left, proceeds = qty, 0.0
                for pr, q in bids:
                    take = min(left, float(q))
                    if take > 0:
                        proceeds += take * pr - taker_fee(take, pr)
                        left -= take
                    if left <= 0: break
                stop = float(plan["stop_loss_dollars"])
                if plan.get("dollars"):
                    stop *= cost / float(plan["dollars"])
                if left > 0 or cost - proceeds >= stop:
                    fail("book", "already inside its own stop: "
                         "buying now costs $%.2f and real buyers "
                         "pay $%.2f back after fees%s, against a "
                         "$%.2f stop" % (cost, proceeds,
                         " for only part of it" if left else "", stop))
        if seconds is None:
            fail("time", "how much time is left is unknown")
        else:
            timing = dynamic_timing({
                "seconds_left": seconds,
                "timeframe_seconds": tf_seconds,
                "volatility": view.get("vol")
                if view.get("vol") is not None
                else numbers.get("volatility"),
                "spot": (snap or {}).get("standin")
                or (snap or {}).get("price"),
                "target": (window or {}).get("target")
                or numbers.get("target"),
                "spread": spread, "liquidity": liquidity,
                "ask_depth_total": round(sum(q * pr for pr, q in asks), 2),
                "uncertainty": uncertainty, "evidence_n": evidence,
                "calibration_error": numbers.get("calibration_error"),
                "price": ask, "calibrated_edge": edge,
                "learning_factor": numbers.get("learning_factor", 1.0),
                "learning_extra_edge":
                    numbers.get("learning_extra_edge"),
                "learning_timing_factor":
                    numbers.get("learning_timing_factor"),
                **self._poll_cadence(snap, window, now, poll_cadence)})
            if binary_entry_error(seconds):
                fail("time", binary_entry_error(seconds))
            if seconds <= 0:
                fail("time", "this market is closed")
        tolerance = plan.get("price_tolerance") \
            or saved_timing.get("price_tolerance") \
            or (timing or {}).get("price_tolerance") or 0.05
        tolerance_pct = plan.get("price_tolerance_pct") \
            or saved_timing.get("price_tolerance_pct") \
            or (timing or {}).get("price_tolerance_pct") or 40.0
        move = None if ask is None or not r["price"] \
            else round(ask - r["price"], 6)
        # Price movement is recorded, never an invented tolerance
        # gate: the fresh chance must still clear the judged bar
        # after exact fees above, on this book, now.
        seen = {"seconds_left": seconds, "spot": (snap or {}).get(
                    "standin") or (snap or {}).get("price"),
                "model_prob": p, "calibrated_prob": calibrated,
                "decision_calibrated_prob": r["calibrated_prob"],
                "fresh_edge": edge, "fill_bar": bar, "book_ask": ask,
                "book_bid": bid, "spread": spread,
                "quote_ask": quote_ask, "quote_book_diff": diff,
                "quote_ts": quote_ts, "book_ts": book_ts,
                "spot_ts": data["spot_ts"],
                "spot_age_seconds": data["spot_age_seconds"],
                "book_age_seconds": data["book_age_seconds"],
                "book_spot_apart_seconds":
                    data["book_spot_apart_seconds"],
                "quote_lag_cents": data["quote_lag_cents"],
                "quote_lag": data["quote_lag"],
                "decision_price": r["price"], "price_move": move,
                "price_tolerance": tolerance,
                "price_tolerance_pct": tolerance_pct,
                "dynamic_timing": timing, "problems": problems,
                "problem_kinds": kinds}
        return problems, seen, {"calibrated": calibrated, "bar": bar,
                                "timing": timing,
                                "tolerance": tolerance,
                                "tolerance_pct": tolerance_pct}

    def _execute_kalshi(self, book, now, ticker=None, snap=None,
                        window=None, model=None, asset="BTC",
                        timeframe=None, poll_cadence=None,
                        reevaluate=None, immediate_ids=None):
        """Pending picks meet a real book of their own market.

        you, 2026-12-16: an approved pick gets its fill attempt
        NOW on the fresh book already in hand (immediate_ids, this
        cycle's own approvals only), with the queue haircut, fees
        and every gate rechecked -- partial depth is a partial
        fill, a broke thesis an honest no-fill. A pick left pending
        by older code still cannot fill on a replayed decision
        book, and no pick fills on the old chance alone: time,
        spot, fresh calibrated chance, data and this pick's own
        price tolerance are all rechecked first."""
        if not book or not book.get("receipt_ts") \
                or entries_held(self.farm):
            return []   # held: a pending pick fills nothing
        if ticker and book.get("ticker") and ticker != book["ticker"]:
            return []    # another market's book never fills this one
        ticker = ticker or book.get("ticker")
        remaining, done = {}, []
        rows = self.farm.q("SELECT * FROM dynamic_picks WHERE lane='kalshi' "
                           "AND state='pending' ORDER BY id")
        for r in rows:
            if ticker and r["symbol"] != ticker:
                continue
            numbers = _numbers(r)
            decided = max(r["created"] or 0,
                          numbers.get("book_ts") or 0)
            if r["id"] not in (immediate_ids or ()) and (
                    book["receipt_ts"] <= decided or (
                        numbers.get("decision_book_id") is not None
                        and numbers["decision_book_id"]
                        == book.get("id"))):
                continue
            w = window if window and window.get("ticker") == r["symbol"] \
                else self.hive.window(r["symbol"]) or {}
            if w.get("close_ts") and w["close_ts"] <= now:
                self.farm.ex("UPDATE dynamic_picks SET state='no_fill',"
                             "reason='Window closed before a fill.' "
                             "WHERE id=?", (r["id"],))
                self._role(r["id"], "Paper Execution", "refuse",
                           "Window closed before a fill; remainder cancelled.",
                           {}, now)
                done.append(r["id"]); continue
            variant = numbers.get("strategy_variant_id") or \
                kalshi_variant_id(numbers.get("asset") or asset,
                                  numbers.get("timeframe")
                                  or timeframe)
            qualified, proof_why, _p = paper_capital_verdict(
                self.farm, variant, "kalshi",
                numbers.get("timeframe") or timeframe)
            if not qualified:
                why = ("Cancelled before any fill, no fake money "
                       "went in: " + proof_why)
                self.farm.ex("UPDATE dynamic_picks SET state='no_fill',"
                             "filled=0,remaining=0,reason=? WHERE id=?",
                             (why, r["id"]))
                self._role(r["id"], "Paper Execution", "refuse", why,
                           {"strategy_variant_id": variant}, now)
                done.append(r["id"]); continue
            problems, seen, fresh = self._fill_recheck(
                r, snap, w, book, now, asset, timeframe, model,
                poll_cadence)
            if problems:
                why = ("Cancelled at the fill recheck, no fake money "
                       "went in: " + "; ".join(problems)
                       + ". A fresh check may judge current prices "
                       "as a new pick.")
                self.farm.ex("UPDATE dynamic_picks SET state='no_fill',"
                             "filled=0,remaining=0,reason=? WHERE id=?",
                             (why, r["id"]))
                self._role(r["id"], "Paper Execution", "refuse", why,
                           seen, book["receipt_ts"])
                if reevaluate is not None and seen["problem_kinds"] \
                        and set(seen["problem_kinds"]) <= {
                            "price", "chance"}:
                    # Fresh trusted data, time in hand, and only
                    # the deal moved: the caller may judge this
                    # same book once as a brand-new pick.
                    reevaluate.append(
                        {"pick_id": r["id"], "symbol": r["symbol"],
                         "side": r["side"], "price": r["price"],
                         "book_ask": seen["book_ask"],
                         "kinds": seen["problem_kinds"],
                         "problems": problems})
                done.append(r["id"]); continue
            # Conditions rougher than at entry shrink the fill;
            # they never grow it past the judged size.
            before = (numbers.get("dynamic_timing") or {}).get(
                "condition_factor")
            scale = min(1.0, fresh["timing"]["condition_factor"] / before) \
                if before and fresh["timing"] else 1.0
            seen["fill_scale"] = round(scale, 4)
            asks = remaining.setdefault(r["side"],
                                        [list(x) for x in book_asks(book, r["side"])])
            fill = walk_book(
                asks, r["contracts"] * scale,
                lambda p, r=r, fresh=fresh:
                fresh["calibrated"] - p - fee_per(p) > 0
                and fresh["calibrated"] - p - fee_per(p)
                >= fresh["bar"] - 1e-12,
                r["dollars"] * scale,
                queue_haircut=QUEUE_HAIRCUT, whole_contracts=True)
            _cost = ((fill["filled"] * (fill["avg_price"] or 0)
                      + fill["fee"]) if fill["filled"] else 0.0)
            _floor = 0.0
            _ev_fill = None
            if fill["filled"]:
                _levels = [(l["price"], l["contracts"])
                           for l in fill["levels"]] or \
                    [(fill["avg_price"], fill["filled"])]
                _ev_fill = ev_mod.ev_range(
                    fresh["calibrated"], r.get("calibrated_prob"),
                    seen.get("book_ask") or r["price"], _levels,
                    lambda q, pr: q * fee_per(pr),
                    haircut=numbers.get("fill_haircut") or 0.0,
                    basis="settlement; recomputed at fill from "
                          "walked levels")
            _tiny = bool(fill["filled"] and _ev_fill
                         and not ev_mod.worth_trading(
                             _ev_fill["ev_dollars"]))
            if _tiny:
                fill = dict(fill, filled=0.0, levels=[])
            for level in fill["levels"]:   # liquidity is spent once
                for a in asks:
                    if a[0] == level["price"]:
                        a[1] = max(0.0, a[1] - level["contracts"])
            state = "open" if fill["filled"] else "no_fill"
            why = ("Fresh recheck passed (%.0f seconds left, chance "
                   "%.1f%%, ask %.1f cents). %g of %g planned "
                   "contracts at %.2f cents average, fee $%.4f, from "
                   "the real book, queue haircut in; shared depth spent "
                   "once.%s"
                   % (seen["seconds_left"], fresh["calibrated"] * 100,
                      seen["book_ask"] * 100, fill["filled"],
                      r["contracts"], (fill["avg_price"] or 0) * 100,
                      fill["fee"],
                      ((" Rougher conditions shrank it to %.0f%%."
                        % (scale * 100)) if scale < 1.0 else "")
                      + ((" Note: " + seen["quote_lag"] + ".")
                         if seen.get("quote_lag") else ""))
                   if fill["filled"] else
                   ("The walked fill's whole expected value is "
                    "under a cent after exact fees; refused "
                    "plainly, money freed." if _tiny else
                    "The real book had nothing left at a price that "
                    "still cleared the fresh recheck after fees; "
                    "cancelled, never chased."))
            # Dollars become what really went in, so an unfilled
            # remainder frees its cash at once instead of staying
            # reserved behind a partial fill.
            if fill["filled"] and _ev_fill:
                numbers["ev"] = _ev_fill
                self.farm.ex("UPDATE dynamic_picks SET expected=?,"
                             "numbers=? WHERE id=?",
                             (_ev_fill["ev_dollars"],
                              json.dumps(numbers, default=str), r["id"]))
            self.farm.ex("UPDATE dynamic_picks SET state=?,fill_ts=?,filled=?,"
                         "avg_price=?,fee=?,reason=?,remaining=?,"
                         "dollars=? WHERE id=?",
                         (state, book["receipt_ts"], fill["filled"],
                          fill["avg_price"], fill["fee"], why,
                          fill["filled"],
                          round(_cost, 6) if fill["filled"]
                          else r["dollars"], r["id"]))
            self._role(r["id"], "Paper Execution",
                       "pass" if fill["filled"] else "refuse", why,
                       dict(seen, levels=fill["levels"]),
                       book["receipt_ts"])
            if fill["filled"]:
                from .alerts import record_engine_alert
                record_engine_alert(
                    self.farm, "fill", "kalshi-pick:%s" % r["id"],
                    why, {"pick_id": r["id"], "fee": fill["fee"]},
                    book["receipt_ts"])
            done.append(r["id"])
        return done


    def _finish(self, r, now, why, vault=None):
        pnl = round(r["pnl"] or 0, 6)
        numbers = _numbers(r)
        if vault is None:
            # The sweep lands in THIS pick's platform's own
            # set-aside (v2.4.0 per-platform accounts), at that
            # platform's percent (its own if set, else the
            # account-wide chosen percent).
            from .money import platform_of_lane
            pct = chosen_vault_pct(
                self.farm, platform_of_lane(r.get("lane")))
            vault = round(pnl * (pct or 0) / 100.0, 6) if pnl > 0 else 0.0
        # A coin campaign already swept its own vault; the caller
        # passes that figure so it is never swept twice.
        low = str(why or "").lower()
        terminal = ("manually_stopped" if "you stopped" in low
                    or "killed by you" in low
                    or "closed by your button" in low else
                    "settled" if any(x in low for x in (
                        "resolved", "settled", "window ended",
                        "market ended")) else "sold_by_plan")
        self.farm.ex("UPDATE dynamic_picks SET state='settled',pnl=?,"
                     "vault=?,remaining=0,monitor_state='DONE',reason=?,"
                     "outcome_ts=?,terminal_reason=? WHERE id=?",
                     (pnl, vault, why, now, terminal, r["id"]))
        plan = json.loads(r["plan"] or "{}")
        caught = any(x in why.lower() for x in
                     ("lost enough", "stopped looking", "time", "profit"))
        lesson = ("Finished %s $%.2f after fees. Analyst was %s. "
                  "Risk %s. Plan, every check, prices and fees stay on "
                  "record; similar future picks must read them. One "
                  "finished record is read before the next similar pick and can change its own size, bar and exit."
                  % ("ahead" if pnl > 0 else "behind", abs(pnl),
                     "right" if pnl > 0 else "wrong",
                     "caught the change and got it out" if caught
                     else "did not get a better exit"))
        self._role(r["id"], "Grader", "pass", why,
                   {"pnl": pnl, "vault": vault, "plan": plan}, now)
        self._role(r["id"], "Memory/Dreaming", "pass", lesson,
                   {"timeframe": _row_timeframe(r), "pnl": pnl,
                    "outcome_ts": now}, now)
        self.hive._transcript(lesson)
        # Finished however it finished -- its own plan, your
        # button, or the window itself -- so no exit approval for
        # it is left waiting for a trade that no longer exists.
        self.hive.resolve_exit_approvals(
            "%s-pick:%s" % (r["lane"], r["id"]), why)
        if r["lane"] == "coins" and r.get("external_id") is not None:
            self.hive.resolve_exit_approvals(
                "coins-campaign:%s" % r["external_id"], why)
        self._keeper_sync(r["id"], now)
        # The finish fires the evidence EVENT (events.py): this
        # settled row is the history crew's trigger, so the alert
        # lands in the record at this moment and the crew's next
        # pass runs its analysts on the event, throttle bypassed
        # -- not up to ten minutes later on the backstop cadence.
        # A picker finishing a trade still does NOT run history
        # work itself: analyzers analyze, pickers pick, history
        # analyzes records; the finish only fires the alert.
        try:
            from . import events
            from .money import platform_of_lane
            events.emit_evidence(
                self.farm, events.SETTLEMENT,
                "Pick %s (%s) finished %s: $%.2f after fees. New "
                "graded evidence for the %s analysts."
                % (r["id"], r.get("symbol") or r.get("lane"),
                   terminal, pnl,
                   platform_of_lane(r.get("lane"))),
                platform=platform_of_lane(r.get("lane")),
                market_key=r.get("symbol"),
                payload={"pick_id": r["id"], "lane": r.get("lane"),
                         "pnl": pnl, "terminal": terminal},
                now=now)
        except Exception:
            pass
        return pnl

    def _exit_kalshi(self, r, bids, now, why):
        return self._sell_kalshi(r, bids, now, why)["text"]

    def _sell_kalshi(self, r, bids, now, why, retry=True):
        """Sell what real buyers are really bidding for, fees in.

        A plan exit tries again next check; your button is one
        press, so what nobody bought simply stays watched and the
        words never promise a retry nobody asked for. A full sale
        settles the pick and closes its waiting exit approval; a
        part sale keeps both the rest and the approval.
        """
        left = r["filled"] if r.get("remaining") is None else r["remaining"]
        sold = proceeds = fees = 0.0; levels = []
        for price, qty in sorted(bids, reverse=True):
            take = min(left - sold, float(qty))
            if take <= 0:
                continue
            fee = taker_fee(take, price)
            sold += take; proceeds += take * price - fee; fees += fee
            levels.append({"price": price, "contracts": round(take, 6),
                           "fee": fee})
            if sold >= left - 1e-9:
                break
        if not sold:
            text = why + (" Nobody was buying, so it could not get "
                          "out yet. It will try again." if retry else
                          " Nobody was buying, so nothing could be "
                          "sold. It stays watched.")
            self.farm.ex("UPDATE dynamic_picks SET monitor_state=?,"
                         "reason=? WHERE id=?",
                         ("EXIT" if retry else "PAUSE", text, r["id"]))
            self._role(r["id"], "Paper Execution", "exit", text,
                       {"bids": bids}, now)
            return {"ok": False, "partial": False, "sold": 0.0,
                    "remaining": left, "proceeds": 0.0, "fees": 0.0,
                    "pnl": r.get("pnl"), "text": text, "reason": text}
        cost = (r["filled"] * r["avg_price"] + (r["fee"] or 0)) * sold / r["filled"]
        r["pnl"] = round((r["pnl"] or 0) + proceeds - cost, 6)
        r["remaining"] = round(left - sold, 6)
        r["exit_proceeds"] = (r.get("exit_proceeds") or 0) + proceeds
        r["exit_fee"] = (r.get("exit_fee") or 0) + fees
        self.farm.ex(
            "UPDATE dynamic_picks SET pnl=?,remaining=?,exit_proceeds=?,"
            "exit_fee=?,monitor_state='EXIT',reason=? WHERE id=?",
            (r["pnl"], r["remaining"], r["exit_proceeds"], r["exit_fee"],
             why, r["id"]))
        text = ("%s Sold %g of %g fake tickets to real buyers for $%.2f "
                "after $%.4f exit fees.%s"
                % (why, sold, left, proceeds, fees,
                   (" The rest is still in and will try again."
                    if retry else
                    " The rest is still in because nobody was "
                    "buying it; it stays watched.")
                   if r["remaining"] else ""))
        self._role(r["id"], "Paper Execution", "exit", text,
                   {"levels": levels, "remaining": r["remaining"]}, now)
        if not r["remaining"]:
            self._finish(r, now, text)
        return {"ok": True, "partial": bool(r["remaining"]),
                "sold": sold, "remaining": r["remaining"],
                "proceeds": round(proceeds, 6), "fees": round(fees, 6),
                "pnl": r["pnl"], "levels": levels,
                "text": text, "reason": text}

    def _kill_saved_book(self, r, left, now):
        """Manual stop from the exact saved book, never a guess."""
        if not r.get("filled") or not r.get("avg_price") or not left:
            return {"ok": False, "partial": False,
                    "reason": "That trade has nothing bought to sell."}
        if r["lane"] == "polymarket":
            signal = self.farm.one(
                "SELECT * FROM polymarket_signals WHERE id=?",
                (r.get("external_id"),)) if r.get(
                    "external_kind") in (None, "", "polymarket_signal") else None
            if not signal or not signal.get("token_id"):
                return {"ok": False, "partial": False, "reason":
                        "The exact Polymarket side owned was not "
                        "saved, so nothing was sold or guessed."}
            book = self.farm.one(
                "SELECT * FROM polymarket_orderbooks WHERE market_id=? "
                "AND token_id=? ORDER BY ts DESC LIMIT 1",
                (signal["market_id"], str(signal["token_id"])))
            if not book or now - float(book.get("ts") or 0) > 600:
                return {"ok": False, "partial": False, "reason":
                        "No fresh Polymarket book is saved, so "
                        "nothing was sold at an old price."}
            walk = executable_sell(
                book.get("bids_json"), left,
                lambda q, price: polymarket_taker_fee(
                    q, price, signal.get("fee_rate"),
                    signal.get("fee_exponent")))
        else:
            shadow = self.farm.one(
                "SELECT * FROM shadow_picks WHERE id=?",
                (r.get("external_id"),)) if r.get(
                    "external_kind") in (None, "", "shadow_pick") else None
            numbers = _numbers(shadow or {})
            book = self.farm.one(
                "SELECT * FROM spot_orderbooks WHERE product=? AND "
                "venue='Binance.US' ORDER BY ts DESC LIMIT 1",
                (r.get("symbol"),))
            if not book or now - float(book.get("ts") or 0) > 900:
                return {"ok": False, "partial": False, "reason":
                        "No fresh coin book is saved, so nothing "
                        "was sold at an old price."}
            walk = executable_sell(
                book.get("bids_json"), left,
                lambda q, price: q * price * float(
                    numbers.get("taker_fee_fraction") or 0),
                slippage_fraction=float(
                    numbers.get("taker_buffer_fraction") or 0))
        if not walk or not walk.get("sellable"):
            return {"ok": False, "partial": False, "reason":
                    "Nobody was buying in the saved book, so "
                    "nothing was sold."}
        sold = float(walk["sellable"])
        cost = (r["filled"] * r["avg_price"] + (r.get("fee") or 0)) \
            * sold / r["filled"]
        r["pnl"] = round((r.get("pnl") or 0) + walk["value"] - cost, 6)
        r["remaining"] = round(float(left) - sold, 6)
        r["exit_proceeds"] = (r.get("exit_proceeds") or 0) + walk["value"]
        r["exit_fee"] = (r.get("exit_fee") or 0) + walk["exit_fees"]
        text = ("You stopped this trade. Sold %g of %g for $%.2f "
                "after fees.%s" % (
                    sold, left, walk["value"],
                    " The rest stays watched because nobody was "
                    "buying it." if r["remaining"] else ""))
        self.farm.ex(
            "UPDATE dynamic_picks SET pnl=?,remaining=?,"
            "exit_proceeds=?,exit_fee=?,reason=? WHERE id=?",
            (r["pnl"], r["remaining"], r["exit_proceeds"],
             r["exit_fee"], text, r["id"]))
        if not r["remaining"]:
            self._finish(r, now, text)
        return {"ok": True, "partial": bool(r["remaining"]),
                "sold": sold, "remaining": r["remaining"],
                "proceeds": walk["value"], "fees": walk["exit_fees"],
                "pnl": r["pnl"], "text": text, "reason": text}

    def kill_arb_by_joshua(self, trade_id, now=None, by_joshua=False):
        if not by_joshua:
            return {"ok": False, "reason":
                    "Only your own Stop this trade button can do that."}
        now = time.time() if now is None else now
        t = self.farm.one("SELECT * FROM arb_trades WHERE id=?",
                          (trade_id,))
        if not t or t.get("state") != "OPEN":
            return {"ok": False, "reason": "That pair is not open."}
        if "Yes+No" not in str(t.get("direction") or ""):
            return {"ok": False, "reason":
                    "No executable book is saved for this price-gap "
                    "trade, so nothing was sold or guessed."}
        _close = pick_close_ts(self.farm.db,
                               {"lane": "kalshi", "symbol": t.get("product")})
        if _close is not None and now >= _close:
            return {"ok": False, "reason":
                    "That market is already closed, waiting for its "
                    "result, so there is nobody to sell to. Nothing "
                    "was sold."}
        try:
            book = self.hive._record_orderbook(t["product"])
        except Exception as e:
            return {"ok": False, "reason":
                    "Fresh prices could not be read (%s), so nothing "
                    "was sold." % e}
        qty = float(t.get("quantity") or 0)
        yes = executable_sell(book.get("yes") or [], qty,
                              kalshi_taker_fee)
        no = executable_sell(book.get("no") or [], qty,
                             kalshi_taker_fee)
        if yes["sellable"] < qty or no["sellable"] < qty:
            return {"ok": False, "partial": False, "reason":
                    "Only %g Yes and %g No of %g pairs could sell "
                    "now, so nothing was sold half-way. The pair "
                    "stays watched." % (yes["sellable"],
                                        no["sellable"], qty)}
        proceeds = yes["value"] + no["value"]
        fees = yes["exit_fees"] + no["exit_fees"]
        net = proceeds - float(t.get("buy_cost") or 0)
        text = ("You stopped this pair: both sides sold for $%.2f "
                "after $%.2f exit fees, $%+.2f in all."
                % (proceeds, fees, net))
        self.farm.ex(
            "UPDATE arb_trades SET state='COMPLETED',sell_proceeds=?,"
            "sell_fee=?,net=?,net_after_fees=?,grade=?,reason=? "
            "WHERE id=? AND state='OPEN'",
            (proceeds, fees, net, net,
             "win" if net > 0 else "loss" if net < 0 else "flat",
             text, trade_id))
        return {"ok": True, "partial": False, "proceeds": proceeds,
                "fees": fees, "pnl": net, "text": text, "reason": text}

    def kill_pick_by_joshua(self, pick_id, now=None, by_joshua=False):
        """your confirmed Kill button for one dynamic pick.

        The button must say so explicitly; without it nothing is
        read from the network and nothing is sold. A Kalshi pick
        meets a fresh real book fetched only for this press, sells
        only what buyers are really bidding for with fees counted,
        and may honestly sell part or none. A coin pick is its
        campaign, closed by the coin lane's own you button and
        then settled here exactly once. Workers never call this.
        """
        if not by_joshua:
            return {"ok": False, "partial": False,
                    "reason": "Only your own Kill button can do "
                              "that. Nothing was sold."}
        r = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                          (pick_id,))
        if not r or r["state"] != "open":
            return {"ok": False, "partial": False,
                    "reason": "That fake trade is not open, so "
                              "nothing was killed."}
        now = time.time() if now is None else now
        if r["lane"] in ("kalshi", "shadow-kalshi", "polymarket"):
            _close = pick_close_ts(self.farm.db, r)
            if _close is not None and now >= _close:
                return {"ok": False, "partial": False,
                        "reason": "That market is already closed, "
                                  "waiting for its result, so there "
                                  "is nobody to sell to. Nothing "
                                  "was sold."}
        if r["lane"] == "coins":
            if r.get("external_id") is None:
                return {"ok": False, "partial": False,
                        "reason": "This coin pick has no campaign "
                                  "behind it, so there was nothing "
                                  "real to sell. It stays watched."}
            out = self.farm.spot.kill_campaign(
                r["external_id"], now=now, by_joshua=True)
            if out.get("ok"):
                self.sync_coin_picks(now)
                text = out.get("reason") or "Closed by your button."
                self.hive.resolve_exit_approvals(
                    "coins-pick:%s" % r["id"], text)
                out = dict(out, partial=False, text=text)
            return out
        left = r["filled"] if r.get("remaining") is None \
            else r["remaining"]
        if r["lane"] in ("polymarket", "shadow-coins"):
            return self._kill_saved_book(r, left, now)
        if r["lane"] not in ("kalshi", "shadow-kalshi") \
                or not r.get("filled") \
                or not r.get("avg_price") or not left:
            return {"ok": False, "partial": False,
                    "reason": "That fake trade has nothing bought "
                              "to sell, so nothing was killed."}
        try:
            book = self.hive._record_orderbook(r["symbol"])
        except Exception as e:
            return {"ok": False, "partial": False,
                    "reason": "Fresh real prices could not be read "
                              "(%s), so nothing was sold or guessed. "
                              "It stays watched." % e}
        bids = sorted(book.get(r["side"]) or [], reverse=True)
        out = self._sell_kalshi(r, bids, now, "You stopped this trade.",
                                retry=False)
        self.hive.audit("admin_kill", out["text"],
                        {"trade": "kalshi-pick:%s" % r["id"],
                         "sold": out["sold"],
                         "remaining": out["remaining"],
                         "fees": out["fees"], "pnl": out["pnl"],
                         "book_id": book.get("id")}, ts=now)
        return out

    def update_pick_plan(self, pick_id, changes, now=None):
        """Whitelisted per-trade plan edit the monitors really read."""
        now = time.time() if now is None else now
        r = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?", (pick_id,))
        if not r or r.get("state") not in ("open", "pending"):
            return {"ok": False, "text": "That trade is not open, so nothing changed."}
        if r.get("lane") in ("kalshi", "shadow-kalshi", "polymarket"):
            _close = pick_close_ts(self.farm.db, r)
            if _close is not None and now >= _close:
                return {"ok": False, "text":
                        "That market is already closed, waiting for "
                        "its result. Its plan cannot change anything "
                        "now, so nothing changed."}
        try: plan = json.loads(r.get("plan") or "{}")
        except Exception: plan = {}
        if not isinstance(plan, dict): plan = {}
        allowed = {
            "kalshi": {"stop_loss_dollars", "profit_dollars", "stop_loss_pct",
                       "profit_pct", "stop_chance", "exit_seconds_left",
                       "hold_to_settlement"},
            "polymarket": {"early_sell_bid"},
        }.get("kalshi" if r.get("lane") == "shadow-kalshi"
              else r.get("lane"))
        if not allowed:
            return {"ok": False, "text": "This trade has no safely changeable plan; it finishes under its saved rules."}
        clean = {}
        for k, v in (changes or {}).items():
            if k not in allowed:
                return {"ok": False, "text": "That plan setting is not one this trade honors; nothing changed."}
            if k == "hold_to_settlement": clean[k] = bool(v)
            elif v is None and k == "exit_seconds_left": clean[k] = None
            else:
                try: v = float(v)
                except Exception: return {"ok": False, "text": "That plan number could not be read; nothing changed."}
                bounds = {"stop_loss_dollars": (0.01, 1000000), "profit_dollars": (0.01, 1000000),
                          "stop_loss_pct": (1, 100), "profit_pct": (1, 500),
                          "stop_chance": (0, 1), "exit_seconds_left": (0, 86400),
                          "early_sell_bid": (0.50, 0.999)}[k]
                if not bounds[0] <= v <= bounds[1]:
                    return {"ok": False, "text": "That plan number is outside the safe range; nothing changed."}
                clean[k] = round(v, 6)
        if not clean:
            return {"ok": False, "text": "No plan change was chosen."}
        plan.update(clean); plan["changed_by_you"] = True
        self.farm.ex("UPDATE dynamic_picks SET plan=? WHERE id=? AND state IN ('open','pending')",
                     (json.dumps(plan), pick_id))
        self._role(pick_id, "Exit Manager", "pass",
                   "You changed this trade's plan. The next check reads the new numbers; planned sells stay automatic.",
                   {"changed": clean, "plan": plan}, now)
        self._keeper_sync(pick_id, now)
        return {"ok": True, "plan": plan, "changed": clean,
                "text": "Plan changed. The next check watches this trade under the new numbers; planned sells stay automatic."}

    def monitor_one(self, snap, window, book, now, asset="BTC",
                    timeframe=None, model=None, only_id=None):
        """Every check, every open pick in this market: hold, pause,
        or get out under that pick's own plan. Same saved prices,
        same book-and-spot check as entry: stale or mismatched
        numbers pause a trade, never move it, and a lagging shown
        quote alone never pauses it either -- the real book marks
        the trade. Another market's book pauses it by name."""
        if not window or not window.get("ticker"):
            return []
        out = []
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE lane IN "
                             "('kalshi','shadow-kalshi') "
                             "AND state='open' AND symbol=?",
                             (window["ticker"],)):
            if only_id is not None and r["id"] != only_id:
                continue    # this pick's own team asked for it alone
            if r.get("fill_ts") and book and book.get("receipt_ts") \
                    and r["fill_ts"] >= book["receipt_ts"]:
                continue    # filled on this book; judged again next poll
            if window.get("close_ts") and window["close_ts"] <= now:
                self.farm.ex(
                    "UPDATE dynamic_picks SET monitor_state='PAUSE',"
                    "reason=? WHERE id=?",
                    ("Closed, waiting for the result. No live sell "
                     "price is claimed; settlement keeps trying "
                     "within its request budget.", r["id"]))
                out.append((r["id"], "PAUSE")); continue
            saved = _numbers(r)
            plan = json.loads(r["plan"] or "{}")
            limits = self.settings()
            if not plan and all(v is not None for v in limits.values()):
                plan = self._plan(dict(r, dollars=r["dollars"] or 0,
                                       contracts=r["filled"],
                                       calibrated_edge=r["edge"],
                                       timeframe=_row_timeframe(r)),
                                  limits)
                self.farm.ex("UPDATE dynamic_picks SET plan=? WHERE id=?",
                             (json.dumps(plan), r["id"]))
            view = self._resolve_model(snap, window, asset, model) \
                if snap else {}
            # This trade's own pause numbers from its plan, set
            # from the pace its checks really run at.
            own = plan.get("dynamic_timing") \
                or saved.get("dynamic_timing") or {}
            max_age = plan.get("pause_age_seconds") \
                or own.get("pause_age_seconds") or DATA_MAX_AGE
            max_apart = plan.get("pause_apart_seconds") \
                or own.get("pause_apart_seconds") or DATA_MAX_APART
            problems, data = self._book_spot_check(
                snap, window, book, now, max_age, max_apart,
                side=r["side"], asset=saved.get("asset") or asset)
            if not plan or plan.get("stop_loss_dollars") is None \
                    or plan.get("profit_dollars") is None:
                # A trade opened before it carried a complete
                # plan pauses honestly; no plan is invented for
                # it after the fact, and settlement still runs.
                problems.append("this trade carries no complete "
                                "plan to watch it under")
            if view.get("prob") is None and snap:
                problems.append(view.get("why") or
                                "the model gives no fresh chance")
            if book and not book_asks(book, r["side"]) \
                    and not (book.get(r["side"]) or []):
                problems.append("the book is empty on this side")
            if problems:
                why = ("Paused: " + "; ".join(problems)
                       + ". Nothing added, nothing sold on stale or "
                       "mismatched numbers.")
                self.farm.ex("UPDATE dynamic_picks SET monitor_state='PAUSE',"
                             "reason=? WHERE id=?", (why, r["id"]))
                seen = dict(data, age=data["spot_age_seconds"],
                            book_age=data["book_age_seconds"],
                            problems=problems, plan=plan)
                self._role(r["id"], "Data Check", "pause", why, seen, now)
                self._role(r["id"], "Exit Manager", "pause", why, seen, now)
                out.append((r["id"], "PAUSE")); continue
            p = view["prob"] if r["side"] == "yes" else 1 - view["prob"]
            seconds = (window["close_ts"] - now
                       if window.get("close_ts")
                       else snap.get("seconds_left"))
            calibrated, uncertainty, n, _, _source = self._calibration(
                r["rule"], p, r["avg_price"] or r["price"], now,
                saved.get("asset") or asset,
                _row_timeframe(r) or timeframe,
                side=r["side"], seconds_left=seconds)
            bids = sorted(book.get(r["side"]) or [], reverse=True)
            best = bids[0][0] if bids else None
            if best is not None:
                calibrated, _weight = ev_mod.p_used(
                    calibrated, best, saved.get("evidence_class"), n)
            left = r["filled"] if r.get("remaining") is None else r["remaining"]
            cost = (r["filled"] * r["avg_price"] + (r["fee"] or 0)) * left / r["filled"]
            walk = executable_sell(bids, left, kalshi_taker_fee) if bids else None
            mark = None if walk is None else round(
                (r["pnl"] or 0) + walk["value"] - cost, 4)
            # The plan was sized on planned dollars; a part fill
            # carries the same percents on the money really in.
            filled_cost = r["filled"] * r["avg_price"] + (r["fee"] or 0)
            scale = filled_cost / plan["dollars"] \
                if plan.get("dollars") else 1.0
            stop = round(plan["stop_loss_dollars"] * scale, 4)
            goal = round(plan["profit_dollars"] * scale, 4)
            numbers = {"chance": calibrated, "best_buyer": best,
                       "mark_pnl": mark, "seconds_left": seconds,
                       "bids": bids[:10], "plan": plan, "past": n,
                       "stop_loss_dollars": stop, "profit_dollars": goal,
                       "remaining": left, "sell_now": (walk or {}).get("value"),
                       "sellable": (walk or {}).get("sellable"),
                       "unsellable": (walk or {}).get("unsellable"),
                       "exit_fees": (walk or {}).get("exit_fees"),
                       "quote_lag_cents": data["quote_lag_cents"],
                       "quote_lag": data["quote_lag"],
                       "book_spot_apart_seconds":
                           data["book_spot_apart_seconds"],
                       "timeframe": _row_timeframe(r)}
            self._role(r["id"], "Analyst/Fair Value", "pass",
                       "Chance now about %.0f%%." % (calibrated * 100),
                       numbers, now)
            self._role(r["id"], "Fees/Liquidity", "pass" if bids else "pause",
                       "Best buyer %s." % ("none" if best is None
                                           else "%.1f cents" % (best * 100)),
                       numbers, now)
            why = None
            if plan.get("hold_to_settlement"):
                why = None
            elif mark is not None and mark <= -stop:
                why = "This trade lost enough under its own plan."
            elif calibrated <= (plan.get("stop_chance") or 0):
                why = "The pick stopped looking profitable."
            elif mark is not None and mark >= goal:
                why = "This trade made its planned profit."
            elif seconds is not None \
                    and plan.get("exit_seconds_left") is not None \
                    and seconds <= plan["exit_seconds_left"] \
                    and calibrated < 0.85:
                why = "Time limit: the window is nearly over and it is not clear enough."
            if why:
                # The plan says SELL; kill permission cannot block it. The length is the one saved with this
                # pick, never the lane that happened to check it, so
                # a type choice can never be read for another length.
                saved_tf = _row_timeframe(r)
                decision = self.hive.exit_decision(
                    "kalshi-pick:%s" % r["id"], "kalshi",
                    "kalshi-%s" % saved_tf if saved_tf else None,
                    reason=why,
                    label="%s %s" % (r["symbol"], r["side"]),
                    now=now, details=numbers)
                numbers = dict(numbers, exit_permission={
                    k: decision.get(k) for k in
                    ("permission", "selected", "source", "action",
                     "approval_id")})
                self._role(r["id"], "Risk", "exit", why, numbers, now)
                self._role(r["id"], "Exit Manager", "exit",
                           why + " Planned sell, not a kill. "
                           "Selling to the real buyers in this "
                           "book, fees counted; what nobody buys "
                           "stays in and tries again.", numbers, now)
                self._exit_kalshi(r, bids, now, why)
                out.append((r["id"], "EXIT"))
            elif not bids:
                why = "Paused: nobody is buying right now. Nothing added."
                self.farm.ex("UPDATE dynamic_picks SET monitor_state='PAUSE',"
                             "reason=? WHERE id=?", (why, r["id"]))
                self._role(r["id"], "Exit Manager", "pause", why,
                           numbers, now)
                out.append((r["id"], "PAUSE"))
            else:
                why = "Holding: the pick still looks good after fees."
                self.farm.ex("UPDATE dynamic_picks SET monitor_state='HOLD',"
                             "reason=? WHERE id=?", (why, r["id"]))
                self._role(r["id"], "Exit Manager", "hold", why,
                           numbers, now)
                out.append((r["id"], "HOLD"))
        return out

    def grade_skipped(self, now=None):
        """Skipped picks checked with no money, taken and skipped
        always read separately. outcome_ts is when the result was
        known, so learning can never read it early."""
        now = time.time() if now is None else now; done = 0
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE lane IN ('kalshi','shadow-kalshi') "
                             "AND state IN ('refused','no_fill') "
                             "AND shadow_pnl IS NULL AND price IS NOT NULL"):
            w = self.hive.window(r["symbol"]) or {}
            if w.get("result") not in ("yes", "no"):
                continue
            won = w["result"] == r["side"]
            # Not an instant fill at the judged price: the next
            # recorded book's ask where one exists, else the judged
            # ask plus the realistic fill haircut, depth haircut
            # named. Shadow is evidence, never tradeable proof.
            numbers = _numbers(r)
            shadow_price, source = None, "judged ask plus fill haircut"
            try:
                books = self.farm.q(
                    "SELECT * FROM kalshi_orderbooks WHERE ticker=? "
                    "AND receipt_ts>? ORDER BY receipt_ts LIMIT 1",
                    (r["symbol"], r["created"]))
            except Exception:
                books = []
            if books:
                book = {"yes": json.loads(books[0]["yes_bids_json"]
                                          or "[]"),
                        "no": json.loads(books[0]["no_bids_json"]
                                         or "[]")}
                asks = book_asks(book, r["side"])
                if asks:
                    shadow_price = asks[0][0]
                    source = "next recorded book"
            if shadow_price is None:
                shadow_price = min(0.99, r["price"]
                                   + (numbers.get("fill_haircut")
                                      or realistic_fill_haircut(
                                          numbers.get("spread"),
                                          r["uncertainty"])))
            shadow = round((1 if won else 0) - shadow_price
                           - fee_per(shadow_price), 6)
            self.farm.ex("UPDATE dynamic_picks SET shadow_result=?,"
                         "shadow_pnl=?,outcome_ts=? WHERE id=?",
                         ("would have won" if won else "would have lost",
                          shadow, now, r["id"]))
            self._role(r["id"], "Grader", "pass",
                       "Skipped pick checked with no money: it %s "
                       "($%.3f a ticket after fees). Future checks read "
                       "taken and skipped separately."
                       % ("would have won" if won else "would have lost",
                          shadow),
                       {"shadow_pnl": shadow,
                        "shadow_fill_price": shadow_price,
                        "shadow_source": source,
                        "queue_haircut": QUEUE_HAIRCUT,
                        "timeframe": _row_timeframe(r)}, now)
            done += 1
        return done + self._grade_skipped_coins(now)

    def _grade_skipped_coins(self, now):
        """Ungraded, honestly: live coins are trend-pullback/daily
        rules, and saved scans do not carry the exact entry limit
        and exit path to replay them. The old three-lot dip grid
        manufactured evidence for a strategy that never ran."""
        return 0

    def grade(self, now=None):
        """Settle what is really left. Money already taken out by a
        part exit stays taken out: only the remaining contracts
        settle, against their share of the cost, and _finish owns
        the vault, outcome time, grader and lesson."""
        now = time.time() if now is None else now
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE "
                             "lane='kalshi' AND state='pending'"):
            w = self.hive.window(r["symbol"]) or {}
            if w.get("result") in ("yes", "no"):
                self.farm.ex("UPDATE dynamic_picks SET state='no_fill',"
                             "reason='Window settled before a fill.' "
                             "WHERE id=?", (r["id"],))
                self._role(r["id"], "Paper Execution", "refuse",
                           "Window settled before a fill; no fake "
                           "money ever went in.", {}, now)
        graded = 0
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE lane='kalshi' "
                             "AND state='open'"):
            w = self.hive.window(r["symbol"]) or {}
            if w.get("result") not in ("yes", "no") or not r["filled"] \
                    or r["avg_price"] is None:
                continue
            won = w["result"] == r["side"]
            left = r["filled"] if r.get("remaining") is None \
                else r["remaining"]
            cost = (r["filled"] * r["avg_price"] + (r["fee"] or 0)) \
                * left / r["filled"]
            already = r["pnl"] or 0.0
            r["pnl"] = round(already + (left if won else 0.0) - cost, 6)
            why = ("Window went %s. %g of %g fake tickets were still "
                   "in and settled; fake result $%.2f after $%.4f entry "
                   "fees%s.%s"
                   % ("Up" if w["result"] == "yes" else "Down", left,
                      r["filled"], r["pnl"], r["fee"] or 0,
                      " and $%.4f exit fees" % r["exit_fee"]
                      if r.get("exit_fee") else "",
                      " $%.2f was already taken out by its own exit "
                      "plan." % already if left < r["filled"] else ""))
            self._finish(r, now, why)
            graded += 1
        return graded

    def process_kalshi(self, snap, window, book, now=None, asset="BTC",
                       timeframe=None, series=None, model=None,
                       poll_cadence=None, new_candidate=True):
        """One market, one poll, always in this order: pending picks
        of that ticker meet this book, open picks are monitored,
        settled and skipped picks are graded, and only then is a
        new candidate judged -- if fake money is enabled. The
        upkeep runs either way, so turning new trades off never
        abandons a trade already in. Extra coins and lengths come
        through here with their own snapshot, window, book and
        model; no network is touched and nothing is real money.
        new_candidate=False is the minute priority recheck of a
        market already pending or open: fill, monitor and grade
        only, never a fresh pick judged on the side -- with one
        narrow exception (you, 2026-12-15). A pending pick
        this very book just cancelled because the price or the
        chance moved is judged again at once, once, as a
        brand-new pick on the same fresh book and spot already in
        hand: no extra request, no waiting for the broad scout or
        its cooldown, the full core crew and gates, and a record
        linked to the cancelled pick. It queues only if it truly
        passes, its fill is attempted now on that book with every
        gate rechecked, a refused one is not pending
        so nothing re-judges it minute by minute, and stale data,
        no time, another pending or open pick on the market,
        Emergency Stop or fake money off all mean no reevaluation.

        Returns a dict: executed and monitored pick ids, graded and
        skipped counts, the candidate judged (or None) and picks,
        the sized result of evaluate()."""
        now = time.time() if now is None else now
        if book and book.get("receipt_ts"):
            now = max(now, book["receipt_ts"])
        if window and window.get("ticker"):
            self.hive.upsert_window(window)
        ticker = (window or {}).get("ticker") or (book or {}).get("ticker")
        view = self._resolve_model(snap, window, asset, model) \
            if snap and window else model
        cancelled = []
        executed = self._execute_kalshi(
            book, now, ticker=ticker, snap=snap, window=window,
            model=view, asset=asset, timeframe=timeframe,
            poll_cadence=poll_cadence, reevaluate=cancelled)
        monitored = self.monitor_one(snap, window, book, now, asset,
                                     timeframe, view)
        graded, skipped = self.grade(now), self.grade_skipped(now)
        candidate, picks = None, []
        # The one reevaluation, or the ordinary new candidate --
        # never both, so one market is judged once a cycle.
        again = bool(cancelled and snap and window and book
                     and self.enabled() and not self.hive.is_stopped()
                     and not entries_held(self.farm)
                     and not self.farm.one(
                         "SELECT id FROM dynamic_picks "
                         "WHERE lane='kalshi' AND symbol=? "
                         "AND state IN ('pending','open')", (ticker,)))
        if (again or new_candidate) and self.enabled() and snap \
                and window and not entries_held(self.farm):
            candidate = self.kalshi_candidate(
                snap, window, book, now, asset=asset,
                timeframe=timeframe, series=series, model=view,
                poll_cadence=poll_cadence)
            if candidate and again:
                first = cancelled[0]
                candidate.update(
                    reevaluates_pick_id=first["pick_id"],
                    reevaluates_pick_ids=[c["pick_id"]
                                          for c in cancelled],
                    reevaluation={
                        "cancelled": cancelled,
                        "why": "The fill recheck cancelled pick %s "
                               "because the price or chance moved, "
                               "so this same fresh book was judged "
                               "at once as a new pick, with no extra "
                               "request." % first["pick_id"]},
                    scanner_reason=(
                        "Judged again at once: pick %s was cancelled "
                        "at this book's fill recheck (%.1f cents "
                        "judged, %.1f cents now), and this is the "
                        "same fresh book and spot, no extra request "
                        "and no scout wait. Every gate below still "
                        "has to pass."
                        % (first["pick_id"],
                           (first["price"] or 0) * 100,
                           (first["book_ask"] or 0) * 100)))
            if candidate:
                picks = self.evaluate([candidate], now)
                approved = {q["id"] for q in picks
                            if q.get("dollars") and q.get("id")}
                if approved and book:
                    executed = executed + self._execute_kalshi(
                        book, now, ticker=ticker, snap=snap,
                        window=window, model=view, asset=asset,
                        timeframe=timeframe,
                        poll_cadence=poll_cadence,
                        immediate_ids=approved)
        return {"executed": executed, "monitored": monitored,
                "graded": graded, "skipped": skipped,
                "candidate": candidate, "picks": picks,
                "reevaluated": bool(again and candidate)}

    def on_poll(self, result, now):
        """Same snapshot and book the recorder already paid for:
        zero extra Kalshi requests. Returns the sized new picks,
        as it always has."""
        return self.process_kalshi(result.snapshot, result.market,
                                   result.orderbook, now)["picks"]

    # -- coin lane ----------------------------------------------------------
    def ranked_portfolio(self, candidates, now=None):
        """Coins, price gaps and Kalshi in one unit: expected
        dollars a day after all fees, worst loss and time tied up.
        Benched/shadow candidates keep their reason and take no
        capital; finished money re-enters here on the next cycle
        because sync/grading run before judging (compounding)."""
        from .strategy import rank_candidates
        allowance = self.effective_limits().get("allowance") or 1000.0
        rows = []
        for c in candidates or []:
            c = dict(c)
            if c.get("lane") == "kalshi":
                days = max(1e-6, (c.get("seconds_left") or 900) / 86400)
                c.setdefault("days_tied_up", days)
                c.setdefault("expected_dollars",
                             c.get("expected") or 0.0)
                c.setdefault("confidence",
                             (c.get("evidence_n") or 0)
                             / ((c.get("evidence_n") or 0) + 50.0))
                if c.get("shadow_only"):
                    c["qualified"] = False
                    c["benched"] = c["shadow_only"]
            if c.get("shadow_only") or c.get("proof_error"):
                c["qualified"] = False
                c["benched"] = c.get("proof_error") or c["shadow_only"]
            elif c.get("lane") in ("kalshi", "coins"):
                # Paper capital is decided by the real gates below,
                # not a $/day proof bar; evidence ranks it instead.
                c["qualified"] = True
                c["benched"] = None
                if c.get("expected_dollars_per_day") is not None \
                        and c.get("proof_size_factor") is not None:
                    c["expected_dollars_per_day_unadjusted"] = \
                        c["expected_dollars_per_day"]
                    c["expected_dollars_per_day"] = round(
                        c["expected_dollars_per_day"]
                        * c["proof_size_factor"], 6)
            if c.get("lane") in ("arbitrage", "price_gap"):
                c.setdefault("expected_dollars", c.get("net") or 0.0)
                c.setdefault("days_tied_up", 1.0)
                if not c.get("executable"):
                    c["qualified"] = False
                    c["benched"] = ("no executable depth on both "
                                    "books after both fees; shadow only")
            c.setdefault("worst_loss_dollars",
                         -(c.get("max_loss") or c.get("dollars") or 0))
            rows.append(c)
        return rank_candidates(rows, allowance)

    def _strategy_evidence(self, product, cfg, allowance, row=None):
        """Backtest + walk-forward on saved candles, cached in this
        process by the newest candle. Zero network. A row may carry
        evidence already computed (tests, a cached scan)."""
        if row and isinstance(row.get("strategy_evidence"), dict):
            e=row["strategy_evidence"]
            return e if e.get("strategy")=="pullback" else None
        from .strategy import cost_stack, evaluate_coin
        by = {}
        try:
            for g in (60, 300, 900, 3600):
                rows = self.farm.spot.candles_tf(product, g) \
                    if g != 3600 else self.farm.spot.candles(product)
                if len(rows) >= 80:
                    by[g] = rows
        except Exception:
            return None
        if not by:
            return None
        key = (product, tuple((g, len(v), v[-1]["ts"])
                              for g, v in sorted(by.items())),
               cfg.get("fee_pct"), allowance)
        cache = getattr(self, "_strategy_cache", None)
        if cache is None:
            cache = self._strategy_cache = {}
        if key not in cache:
            costs = cost_stack(cfg.get("fee_pct") or 0.6,
                               (row or {}).get("spread_pct") or 0.05,
                               cfg.get("slippage_pct") or 0.1,
                               cfg.get("margin_pct") or 0.2)
            # Scanner execution is trend pullback only; daily
            # breakout/SMA have their own exact paper lanes, and
            # grid/momentum evidence cannot size a different trade.
            ranked = evaluate_coin(by, costs, allowance or 1000.0,
                                   strategies=("pullback",))
            cache[key] = ranked[0] if ranked else None
            if cache[key]:
                cache[key] = dict(cache[key], all_slots=[
                    {k: r.get(k) for k in
                     ("strategy", "granularity", "qualified",
                      "expected_dollars_per_day", "benched")}
                    for r in ranked])
        return cache[key]

    def release_unfilled_coins(self, now=None, force_weakest=False):
        """Release EVERY $0 approved coin reservation at once.

        you, 2026-12-16: approved paper buys the same cycle or
        is refused; it never parks below market. Only a campaign
        with no quantity, no fill row and no fee is touched, so a
        real position can never be cancelled here. The fresh scan
        that follows rejudges the coin from current numbers."""
        now = time.time() if now is None else now
        if entries_held(self.farm):
            return []   # open campaigns untouched while held
        released = []
        campaigns = {c["id"]: c for c in self.farm.spot.campaigns()}
        rows = []
        for r in self.farm.q(
                "SELECT * FROM dynamic_picks WHERE lane='coins' "
                "AND state='open' AND external_id IS NOT NULL"):
            c = campaigns.get(r["external_id"])
            if not c or c["state"] == "CLOSED" or c.get("fees") or \
                    any(l.get("qty") or l.get("cost")
                        for l in c["lots"]):
                continue
            fills = self.farm.one(
                "SELECT COUNT(*) c FROM spot_fills WHERE campaign_id=?",
                (c["id"],))
            if fills and fills["c"]:
                continue
            rows.append((r, c))
        rows.sort(key=lambda x: (x[0].get("edge") or 0, x[0]["created"]))
        for r, c in rows:
            why = ("Cancelled $0 approved reservation: $%.2f had "
                   "bought nothing (no fill, no fee, no quantity), "
                   "so the reservation was released first and the "
                   "coin is rejudged on the fresh scan. Approved "
                   "paper buys now or is refused; no money was lost "
                   "or counted twice."
                   % (r["dollars"] or 0))
            self.farm.ex("UPDATE dynamic_picks SET state='refused',"
                         "monitor_state=NULL,reason=? WHERE id=?",
                         (why, r["id"]))
            c["state"], c["close_reason"] = "CLOSED", why
            self.farm.spot._store(c)
            self._role(r["id"], "Portfolio", "release", why,
                       {"campaign": c["id"], "dollars": r["dollars"]},
                       now)
            released.append(r["id"])
        return released

    def _resize_campaign(self, campaign, add, now, why,
                         strategy_variant_id=None,
                         expected_strategy=None, ask=None):
        """Add capital ONLY after fresh full gates. History is
        appended, never rewritten; held lots are untouched.
        The entries hold, a bench or a proven-negative record
        adds nothing; unproven was already sized by the gates."""
        # The campaign's own variant, never the fresh candidate's:
        # an add lives under the plan the campaign was opened
        # under, so a benched old variant cannot borrow a new
        # horizon's clean record. No saved variant means it was
        # opened before the horizon change.
        variant = (campaign.get("params") or {}).get(
            "strategy_variant_id") or coin_variant_id(
                campaign["product"], campaign["strategy"],
                version="v1")
        if entries_held(self.farm) or (
                expected_strategy
                and expected_strategy != campaign["strategy"]) or \
                not paper_capital_verdict(self.farm, variant,
                                          "coins")[0]:
            return False
        if not ask or ask <= 0:
            return False        # an approved add buys now or not at all
        from .spot import _buy, execution_fees
        fees = execution_fees()
        if campaign.get("strategy") in ("CYCLE_GRID","SINGLE_POSITION"):
            return False  # dead grid / converted position: no adds
        deploy = add
        if deploy < 10.0:
            return False
        campaign["cash"] += add
        campaign["start_money"] += add
        campaign["hwm"] = (campaign.get("hwm") or 0) + add
        lot = {"level": ask, "money": deploy, "qty": 0.0,
               "cost": 0.0, "sold_ts": None, "sold_price": None}
        campaign["lots"].append(lot)
        fills = []
        cfg = campaign["params"].get("cfg") or {}
        price = ask * (1 + (cfg.get("slippage_pct") or 0) / 100)
        if not _buy(campaign, lot, now, price,
                    "approved add bought now at the real Coinbase "
                    "ask $%.6f plus slippage, %.2f%% taker fee (%s)"
                    % (ask, fees["taker"] * 100, fees["preset"]),
                    fills, fee_rate=fees["taker"]):
            campaign["lots"].remove(lot)
            campaign["cash"] -= add
            campaign["start_money"] -= add
            campaign["hwm"] -= add
            return False
        if campaign.get("strategy") != "CYCLE_GRID" and \
                campaign["lots"] and campaign["lots"][0].get("qty"):
            # The trend exit watches one lot; merge the add into it
            # so the automatic trail/boundary covers every coin.
            main = campaign["lots"][0]
            main["qty"] += lot["qty"]; main["cost"] += lot["cost"]
            main["money"] += lot["money"]
            campaign["lots"].remove(lot)
        campaign["params"].setdefault("resize_history", []).append(
            {"ts": now, "added": round(add, 2), "why": why,
             "bought": round(fills[0]["price"]
                             * fills[0]["quantity"]
                             + fills[0]["fee"], 2),
             "fill": fills[0]})
        self.farm.spot._store(campaign)
        for f in fills:
            self.farm.ex("INSERT INTO spot_fills(campaign_id,ts,side,"
                         "price,quantity,fee,reason) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (campaign["id"], f["ts"], f["side"],
                          f["price"], f["quantity"], f["fee"],
                          f["reason"]))
        return True

    def coin_candidates(self, rows, now=None, start=False,
                        deadline=None):
        """Scanner rows through the same chain. A row may name its
        timeframe ('15m', '1h', '1d', or timeframe_seconds); the
        scanner's own hourly candles are the default, and each
        length learns apart. A coin already pending, open or in a
        live campaign is skipped, never doubled. Campaigns only
        start when you typed the coin numbers and loss rule;
        otherwise picks are judged and sized on paper, never faked
        as fills. A campaign is funded whole at or over the
        minimum its own lots and volatility need, or it is $0 in
        plain words, never inflated and never thinned.

        The edge here is a cost clearance, not an expected profit:
        a trend coin's setup move over its own timeframe horizon
        (coin_horizon_plan), beyond the exact compounded hurdle
        of both fees, the typed margin and slippage, plus the
        spread. The scanner's
        mean-reversion reading, candle count and state chance ride
        along for sizing; a saved backtest for this coin can only
        shrink size, never inflate it.
        """
        from . import calculations as calc
        from .spot import campaign_shape, execution_fees
        now = time.time() if now is None else now
        spot = self.farm.spot
        fees = execution_fees()
        self.sync_coin_picks(now)   # closed campaigns free their coin
        if entries_held(self.farm):
            return []   # scans saved, open synced, no new pick
        spot.convert_grid_positions(now)
        self.release_unfilled_coins(now)
        cfg, limits = spot.settings(), self.effective_limits()
        # The coin gates are learned values owned by the edge
        # analyst (edge.py); the literals they replace are priors.
        from . import edge as _edge
        coin_gates = _edge.params_for(self.farm, "coins", "spot",
                                      create=False)
        busy = {r["symbol"] for r in self._open() if r["lane"] == "coins"}
        busy |= {c["product"] for c in spot.campaigns()
                 if c["state"] != "CLOSED"}
        available = spot.balance().get("available")
        tested = {}
        for r in (spot.last_backtest() or {}).get("results") or []:
            if r.get("start_money"):
                tested.setdefault(r["product"], []).append(
                    (r["equity"] + r["vault"] - r["start_money"])
                    / r["start_money"])
        cands, seen_products = [], set()
        open_by_product = {r["symbol"]: r for r in self._open()
                           if r["lane"] == "coins"}
        for r in rows:
            if r.get("product") in seen_products:
                continue
            seen_products.add(r.get("product"))
            resize_of = None
            if r.get("product") in busy:
                if not (start and r.get("product") in open_by_product):
                    continue
                # Existing campaign re-judged through the SAME full
                # gates on a normal cycle; no blind top-up.
                resize_of = open_by_product[r["product"]]["id"]
            tf, tf_seconds = timeframe_info(
                r.get("timeframe"), r.get("timeframe_seconds"))
            if not tf:
                tf, tf_seconds = timeframe_info("1h")
            detail = r.get("detail") or {}
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except Exception:
                    detail = {}
            strategy = ("TREND_PULLBACK"
                        if r.get("state") == "UPTREND" else None)
            costs = None
            if cfg.get("fee_pct") is not None:
                # Verified venue-matched Coinbase starting tier:
                # taker to buy now, maker for the planned limit
                # sell. Compounded, never an additive approximation
                # that invented clearance at the hurdle.
                # Exits pay the taker fee in spot.advance, so the
                # gate charges taker + taker, never maker optimism.
                costs = float(calc.cost_hurdle(
                    fees["taker"], fees["taker"],
                    (cfg.get("margin_pct") or 0) / 100,
                    (cfg.get("slippage_pct") or 0) / 100)) \
                    + (r.get("spread_pct") or 0) / 100.0
            if costs is None or strategy:
                # A trend clearance waits for the final timeframe
                # below: measured over that signal's own horizon,
                # never a daily move borrowed by a fast signal.
                edge = None
            elif r.get("spacing_pct") is None:
                edge = None
            else:
                edge = r["spacing_pct"] / 100.0 - costs
            shape = campaign_shape(strategy or "TREND_PULLBACK",
                                   r.get("atr_pct"))
            ou = detail.get("ou") or {}
            candles = detail.get("candles")
            if not candles:
                row = self.farm.one(
                    "SELECT COUNT(*) c FROM spot_candles WHERE product=?",
                    (r["product"],))
                candles = int((row or {}).get("c") or 0)
            phi = ou.get("phi")
            uncertainty = (round(math.sqrt(max(0.0, 1 - phi ** 2)
                                           / candles), 4)
                           if phi is not None and candles else 0.08)
            probs = detail.get("probs") or {}
            prob = probs.get("up" if strategy == "TREND_PULLBACK"
                             else "range")
            past = tested.get(r["product"]) or []
            backtest_return = (round(sum(past) / len(past), 6)
                               if len(past) >= 3 else None)
            backtest_factor = (max(0.5, 1.0 + 5.0 * backtest_return)
                               if backtest_return is not None
                               and backtest_return < 0 else 1.0)
            allowance = round((r.get("volume_usd") or 0)
                              * coin_gates["size_volume_share"], 2)
            drawdown = cfg.get("drawdown_pct")
            evidence = self._strategy_evidence(
                r["product"], cfg, limits.get("allowance") or 1000.0, r)
            from .strategy import target_dollars as _target
            dynamic = True  # each coin own horizon; old spot numbers never govern
            goal_pct, days = cfg.get("goal_pct"), cfg.get("days")
            if strategy and evidence and evidence.get("qualified"):
                tf, tf_seconds = timeframe_info(
                    seconds=evidence["granularity"])
            # One clock, goal and stop, derived together for a
            # NEW campaign. Dynamic test bounds are assistant
            # test numbers, so the derived plan stands whole;
            # typed spot numbers are your limits, so they
            # can only shorten the clock (the move is remeasured
            # over it) or lower the goal and stop, never stretch
            # a fast signal into a day-long hold. An existing
            # campaign being rejudged for an add keeps its own
            # opened plan in the engine either way.
            horizon = coin_horizon_plan(
                tf_seconds, r.get("atr_pct"), costs,
                atr_seconds=r.get("atr_seconds") or 3600,
                max_seconds=(cfg.get("days") * 86400
                             if not dynamic and cfg.get("days")
                             else None),
                setup_share=coin_gates["setup_move_share"],
                stop_atr=coin_gates["stop_atr"]) if strategy else None
            if horizon:
                edge = horizon["setup_move_pct"] / 100.0 - costs
                goal_pct = round(horizon["goal_pct"], 2)
                drawdown = round(horizon["drawdown_pct"], 2)
                days = horizon["days"]
                if not dynamic:
                    if cfg.get("goal_pct") is not None:
                        goal_pct = min(goal_pct, cfg["goal_pct"])
                    if cfg.get("drawdown_pct") is not None:
                        drawdown = min(drawdown,
                                       cfg["drawdown_pct"])
            # Walk-forward evidence sizes paper; only a substantial
            # negative record refuses it. Thin, under the $/day bar
            # or missing is unproven, and the scanner, cost
            # clearance, spread, volume and loss-plan gates below
            # are the real decision.
            oos = (evidence or {}).get("out_of_sample") or {}
            oos_n = int(oos.get("trades") or 0)
            oos_net = oos.get("net_dollars")
            if not strategy:
                evidence_refusal = (
                    "Refused: %s is %s; the scanner's range signal "
                    "was the proven-negative dip grid (lost 57.3%% "
                    "hourly and 91.2%% daily even at zero costs), so "
                    "no grid, relabel or parked money. Daily "
                    "breakout/SMA lanes judge their own signals."
                    % (r["product"], r.get("state")))
                evidence_factor, evidence_note = 0.0, evidence_refusal
            elif evidence and oos_net is not None and oos_net <= 0 \
                    and oos_n >= PROVEN_NEGATIVE_MIN_TRADES:
                evidence_refusal = (
                    "Refused: the best walk-forward slot lost $%.2f "
                    "out-of-sample after all fees over %d trades; "
                    "that is evidence against this coin, so no "
                    "paper capital until the record changes."
                    % (abs(oos_net), oos_n))
                evidence_factor, evidence_note = 0.0, evidence_refusal
            elif evidence and evidence.get("qualified"):
                evidence_refusal, evidence_factor = None, 0.85
                evidence_note = ("Positive walk-forward evidence "
                                 "over the meaningful bar; not strict "
                                 "proof, so paper size is 85%.")
            elif evidence and oos_net is not None and oos_net <= 0 \
                    and oos_n:
                evidence_refusal, evidence_factor = None, 0.50
                evidence_note = ("Thin negative walk-forward record "
                                 "(%d trades); paper size is cut to "
                                 "50%%, real gates unchanged." % oos_n)
            elif evidence and oos_net:
                evidence_refusal, evidence_factor = None, 0.85
                evidence_note = ("Positive walk-forward record, "
                                 "thin or under the $/day bar; paper "
                                 "size is 85%.")
            else:
                evidence_refusal, evidence_factor = None, 0.75
                evidence_note = ("No walk-forward record for this "
                                 "coin yet; unproven paper size is "
                                 "75%, real gates unchanged.")
            cands.append({
                "lane": "coins", "symbol": r["product"], "rule": "Coin scanner",
                "strategy_variant_id": coin_variant_id(
                    r["product"], strategy, tf),
                "asset": str(r["product"]).split("-")[0],
                "timeframe": tf, "timeframe_seconds": tf_seconds,
                "timeframe_label": r.get("timeframe_label")
                or r.get("timeframe"),
                "timeframe_reason": r.get("timeframe_reason"),
                "speed": speed_label(tf_seconds),
                "side": "long", "group_key": "crypto-long",
                "strategy": strategy, "cost_fraction": costs,
                "spacing_pct": r.get("spacing_pct"),
                "volume_usd": r.get("volume_usd"),
                "resize_of": resize_of,
                "strategy_evidence": evidence,
                "strategy_name": (evidence or {}).get("strategy"),
                "expected_dollars_per_day": (evidence or {}).get(
                    "expected_dollars_per_day"),
                "target_dollars": _target(
                    limits.get("account_worth") or limits.get("allowance") or 0.0,
                    (r.get("atr_pct") or 1.0) * 4.9, days or 1.0),
                "shadow_only": evidence_refusal,
                "strategy_refusal": evidence_refusal,
                "evidence_factor": evidence_factor,
                "evidence_note": evidence_note,
                "strategy_benched_text": (evidence or {}).get(
                    "benched"),
                "fee_assumption": (
                    "verified Coinbase starting tier (%s): %.2f%% "
                    "taker buy now, %.2f%% maker planned limit; "
                    "typed slippage and margin also counted"
                    % (fees["preset"], fees["taker"] * 100,
                       fees["maker"] * 100)),
                "fee_preset": fees["preset"],
                "maker_fee_pct": fees["maker"] * 100,
                "scanner_score_plain": (
                    "%.0f/100 ranking score only -- not a chance, "
                    "not profit" % ((r.get("score") or 0) * 100)),
                "spot_available": available,
                "deploy_fraction": round(shape["deploy_fraction"], 6),
                "viable_minimum": shape["viable_minimum"],
                "min_lots": shape["min_lots"], "max_lots": shape["max_lots"],
                "ou_phi": phi, "ou_half_life_hours": ou.get("half_life_hours"),
                "ou_z": ou.get("z"), "state_probability": prob,
                "grid_ok": r.get("grid_ok"), "scanner_score": r.get("score"),
                "backtest_campaigns": len(past),
                "backtest_return": backtest_return,
                "backtest_factor": backtest_factor,
                "price": r.get("ask"), "model_prob": None,
                "calibrated_prob": None, "edge": edge,
                "min_edge": 0.0,  # costs already include margin; learning may raise
                "calibrated_edge": edge, "uncertainty": uncertainty,
                "evidence_n": candles,
                "evidence_source": "hourly candles behind the scanner "
                "reading; finished and skipped picks are read by "
                "learning, a saved backtest can only shrink size",
                "accuracy_reason": (
                    "History check: %d hourly candles behind this "
                    "reading%s, cost clearance %.2f%%. That clearance "
                    "is not a profit forecast."
                    % (candles,
                       ", measured mean reversion half-life %.1f hours"
                       % ou["half_life_hours"]
                       if ou.get("half_life_hours") else "",
                       (edge or 0) * 100)),
                "accuracy_refusal": (
                    "Accuracy check kills it: the measured move does "
                    "not clear both fees, spread, slippage and your "
                    "margin (%d hourly candles)." % candles),
                "downside": (drawdown or 6) / 100,
                "campaign_goal_pct": goal_pct,
                "campaign_drawdown_pct": drawdown,
                "campaign_days": days, "horizon_plan": horizon,
                "risk_error": None,  # own drawdown sizes it; no global loss setting
                # Not depth: no coin order book is recorded, so size
                # is capped by an allowance from traded volume.
                "liquidity": allowance,
                "liquidity_cap_name": "volume allowance",
                "liquidity_reason": "Not real order-book depth: $%.2f "
                "size allowance from 0.1%% of traded volume; both "
                "fees, spread, slippage and margin already counted."
                % allowance,
                "liquidity_refusal": "No traded volume to base a size "
                "allowance on, or the spread is too wide.",
                "spread": (r.get("spread_pct") or 0) / 100,
                "max_spread": coin_gates["candidate_max_spread"],
                "age_seconds": max(0.0, now - r["ts"]), "max_age": 600,
                "quote_ts": r["ts"],
                "data_check_reason": "Scan is fresh; judged on its "
                "own ask, spread and volume.",
                "feeds": 1, "feeds_needed": 1,
                "scanner_ok": bool(r.get("passed")),
                "scanner_reason": r.get("reasons"),
                "market_state": r.get("state"),
                "volatility": r.get("atr_pct"),
                "fee_pct": fees["taker"] * 100,
                "slippage_pct": cfg.get("slippage_pct"),
                "analyst_reason": (
                    "Measured setup move over this %s signal's own "
                    "%.1f-hour limit, against both fees, spread, "
                    "slippage and margin; a pullback has no grid "
                    "spacing and no probability is invented."
                    % (tf, horizon["horizon_seconds"] / 3600.0)
                    if strategy == "TREND_PULLBACK" and horizon else
                    "No measured ATR or cost stack, so no horizon "
                    "move is invented."
                    if strategy == "TREND_PULLBACK" else
                    "No live scanner signal in this state; the dip "
                    "grid is proven negative and refused.")})
        qualified = [c for c in cands if not c.get("shadow_only")
                     and not c.get("resize_of")]
        full = self.farm_full_status(
            now, [c["symbol"] for c in qualified]) if qualified else {}
        if full.get("full"):
            from .alerts import record_engine_alert
            record_engine_alert(self.farm, "cap_full", "coins",
                                full["text"], full, now)
            self.release_unfilled_coins(now, force_weakest=True)
        cands.sort(key=lambda c: -(c.get("expected_dollars_per_day")
                                   or 0.0))
        sized = self.evaluate(cands, now, execute="pending",
                              deadline=deadline)
        if not (start and not spot.missing()):
            for c in sized:
                if c["dollars"]:
                    self.farm.ex("UPDATE dynamic_picks SET state='judged',"
                                 "monitor_state=NULL WHERE id=?",
                                 (c["id"],))
        if start and not spot.missing():
            for c in sized:
                if c["dollars"] and c.get("resize_of"):
                    old = self.farm.one(
                        "SELECT * FROM dynamic_picks WHERE id=?",
                        (c["resize_of"],))
                    campaign = next(
                        (x for x in spot.campaigns()
                         if (old or {}).get("lane") == "coins"
                         and x["id"] == (old or {}).get("external_id")),
                        None)
                    if campaign:
                        why = ("Fresh full gates passed, so $%.2f was "
                               "added to the existing %s campaign and "
                               "all of it bought now "
                               "at the real ask. No blind top-up; "
                               "history appended."
                               % (c["dollars"], c["symbol"]))
                        added = self._resize_campaign(
                            campaign, c["dollars"], now, why,
                            c.get("strategy_variant_id"),
                            c.get("strategy"), ask=c.get("price"))
                        result = ({"ok": True, "reason": why,
                                   "campaign": campaign} if added else
                                  {"ok": False,
                                   "reason": "Entries held, benched or "
                                   "proven negative; nothing was "
                                   "added."})
                    else:
                        result = {"ok": False,
                                  "reason": "Existing campaign not "
                                            "found; nothing added."}
                    self.farm.ex(
                        "UPDATE dynamic_picks SET state=?,reason=?,"
                        "external_id=?,monitor_state=? WHERE id=?",
                        ("open" if result["ok"] else "refused",
                         result["reason"],
                         (result.get("campaign") or {}).get("id"),
                         "HOLD" if result["ok"] else None, c["id"]))
                    self._role(c["id"], "Paper Execution",
                               "pass" if result["ok"] else "refuse",
                               result["reason"],
                               {"resize_of": c["resize_of"]}, now)
                    continue
                if c["dollars"]:
                    result = spot.start_campaign(
                        c["symbol"], now=now, money=c["dollars"],
                        plan_numbers={
                            "goal_pct": c.get("campaign_goal_pct"),
                            "drawdown_pct":
                                c.get("campaign_drawdown_pct"),
                            "days": c.get("campaign_days")},
                        strategy_variant_id=c.get(
                            "strategy_variant_id"),
                        expected_strategy=c.get("strategy"))
                    self.farm.ex(
                        "UPDATE dynamic_picks SET state=?,reason=?,"
                        "external_id=?,monitor_state=? WHERE id=?",
                        ("open" if result["ok"] else "refused",
                         result["reason"],
                         (result.get("campaign") or {}).get("id"),
                         "HOLD" if result["ok"] else None, c["id"]))
                    self._role(c["id"], "Paper Execution",
                               "pass" if result["ok"] else "refuse",
                               result["reason"], {}, now)
        for c in sized:
            self._keeper_sync(c["id"], now)
        return sized

    def sync_coin_picks(self, now=None):
        """Open coin picks follow their real campaign: ACTIVE holds,
        SUSPENDED pauses, CLOSED settles exactly once. The result is
        cash plus the campaign's own vault minus its starting money
        (its realized money, fees already inside), and that vault
        is carried over, never swept a second time. Skipped coins
        are shadow-graded from later scans. No network: campaign
        state is whatever the coin lane last recorded."""
        now = time.time() if now is None else now
        campaigns = {c["id"]: c for c in self.farm.spot.campaigns()}
        out = {"held": 0, "paused": 0, "settled": 0, "skipped": 0}
        for r in self.farm.q("SELECT * FROM dynamic_picks WHERE "
                             "lane='coins' AND state IN ('pending','open') "
                             "AND external_id IS NOT NULL"):
            c = campaigns.get(r["external_id"])
            if c and c["state"] == "CLOSED":
                r["pnl"] = round(c["cash"] + c["vault"]
                                 - c["start_money"], 6)
                self.farm.ex("UPDATE dynamic_picks SET fee=? WHERE id=?",
                             (c["fees"], r["id"]))
                why = ("Coin campaign closed%s: $%.2f realized after "
                       "$%.4f fees, $%.2f already set aside by the "
                       "campaign itself and not swept again."
                       % (": " + c["close_reason"]
                          if c.get("close_reason") else "",
                          r["pnl"], c["fees"], c["vault"]))
                self._role(r["id"], "Exit Manager", "exit", why,
                           {"campaign": c["id"], "cash": c["cash"],
                            "vault": c["vault"],
                            "start_money": c["start_money"],
                            "realized": c["realized"],
                            "fees": c["fees"]}, now)
                self._finish(r, now, why, vault=c["vault"])
                out["settled"] += 1; continue
            if c and c["state"] == "ACTIVE":
                state, why = "HOLD", (
                    "Holding: the coin campaign is active under its own "
                    "goal, drawdown and days; $%.2f realized so far, "
                    "$%.4f fees." % (c["realized"], c["fees"]))
            elif c:
                state, why = "PAUSE", (
                    "Paused: the coin campaign is suspended%s. Nothing "
                    "added." % (": " + c["close_reason"]
                                if c.get("close_reason") else ""))
            else:
                state, why = "PAUSE", ("Paused: this pick's campaign "
                                       "cannot be found; nothing "
                                       "guessed.")
            self.farm.ex("UPDATE dynamic_picks SET monitor_state=?,"
                         "reason=?,fee=? WHERE id=?",
                         (state, why, c["fees"] if c else r["fee"],
                          r["id"]))
            # A recheck row every cycle, bought vs waiting in plain
            # numbers -- open campaigns used to have zero post-entry
            # rows while prices moved.
            bought = sum(l.get("cost") or 0 for l in c["lots"]) if c else 0
            last = self.farm.one(
                "SELECT MAX(ts) ts FROM dynamic_roles WHERE pick_id=? "
                "AND role='Exit Manager' AND verdict IN ('hold','pause')",
                (r["id"],))
            if not last or last["ts"] != now:
                self._role(r["id"], "Exit Manager",
                           "hold" if state == "HOLD" else "pause",
                           why + " Recheck: $%.2f bought, $%.2f "
                           "waiting to buy, $%.2f reserve."
                           % (bought,
                              max(0.0, self._cap_exposure(r) - bought),
                              max(0.0, (r["dollars"] or 0)
                                  - self._cap_exposure(r))),
                           {"campaign": c["id"] if c else None,
                            "campaign_state": c["state"] if c else None,
                            "bought": round(bought, 2),
                            "last_price": c["last_price"] if c else None,
                            "timeframe": _row_timeframe(r)}, now)
            out["held" if state == "HOLD" else "paused"] += 1
        out["skipped"] = self._grade_skipped_coins(now)
        return out
