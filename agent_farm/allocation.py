"""Learned allocation: how much of each platform's own money a
pick may use, decided by that platform's own record -- not by
fixed constants.

Joshua's order (2026-12-18): the 5% per-trade cap and the 10%
event-group cap in governor.py were the assistant's fixed
numbers, and he rejected them. What replaces them:

* Every platform has its own paper account (money.py). Sizing
  for a pick is judged against ITS platform's balance, never
  the whole pot.
* Each platform has sizing parameters -- an effective Kelly
  fraction, a per-trade risk bound and an event-group bound as
  fractions of the platform's own balance, and a share weight
  that splits new money between platforms. They START at the
  old research priors (fractional Kelly 0.10-0.25 by graded
  skill, 5% per-trade, 10% per-group -- the numbers that used
  to be constants) and are then ADJUSTED, per platform, by an
  allocation analyst reading that platform's own allocation
  outcomes: size chosen vs result after fees. Every adjustment
  is written to ``allocation_adjustments`` with its before and
  after values and the evidence behind it, so the Learning map
  can show exactly what changed and what happened next.
* A trade also has a MINIMUM VIABLE SIZE computed from its own
  numbers (the venue's own minimum and enough contracts that
  one contract's granularity and the exact fee stop dominating
  the trade). The learned bound never sizes below it: if the
  platform's free cash cannot fund the minimum viable size,
  the pick is refused and the reason says so in plain words.
  On a small balance the minimum viable size is therefore a
  LARGER share of the account than on a big one -- the sizing
  follows the fee math, not a fixed percent.
* The hard safety floor is NOT here and did not move: the
  governor's drawdown taper, loss-streak cooldown and narrow
  lockout, the Emergency Stop, fresh-quote rechecks, real
  executable prices and exact fees all still bind exactly as
  before. This module only decides size bounds; it never
  picks, never analyzes a market, and never places anything.

The AllocationAnalyst is an ANALYZER role (architecture.py's
rule: analyzers only analyze). It reads the platform's settled
record and the governor's metrics, and writes parameter
adjustments. It is run by the history/records crew's pass, the
same crew that runs the learning cycle -- never by a picker.

HOW THE ANALYST SETS A VALUE
----------------------------
The ranges and the step cap this module used to carry are
gone, on the same ruling that took them out of the edge
analyst: a governing value is a worker's decision from the
record, set to whatever the data says is best -- not a nudge
inside a range somebody wrote at build time. The analyst
reads the platform's FULL settled record and computes each
value directly:

* the Kelly fraction is the stake multiplier whose growth on
  the record's own per-pick returns (profit per dollar
  staked, after fees) is highest;
* the per-trade bound is the bound under which replaying the
  record trade by trade, each stake capped at that share of
  the platform's worth at the time, would have compounded
  fastest; the event-group bound is the same replay over the
  record's groups;
* the share weights divide each platform's best average
  growth per trade by the mean across platforms.

A value moves only when the record's own arithmetic says a
different value compounds better than the one in force --
never by a step, never toward a range edge. The PRIORS below
are just starting values for a platform with no record yet;
the analyst replaces them as soon as the record speaks.
"""
import json
import math
import time

PLATFORMS = ("kalshi", "polymarket", "coins")
PLATFORM_LANES = {"kalshi": ("kalshi", "shadow-kalshi"),
                  "polymarket": ("polymarket",),
                  "coins": ("coins", "shadow-coins")}


def _platform_of_lane(lane):
    for p, lanes in PLATFORM_LANES.items():
        if lane in lanes:
            return p
    return None

# Starting priors -- the values the old constants held, kept
# ONLY as the values a platform starts from before its own
# allocation record exists. Every one of them is adjustable by
# the analyst, per platform, from recorded evidence.
PRIOR_MAX_RISK_FRACTION = 0.05    # was governor.PER_TRADE_CAP
PRIOR_GROUP_FRACTION = 0.10       # was governor.EVENT_GROUP_CAP
PRIOR_SHARE_WEIGHT = 1.0

# There are no analyst ranges, no step cap and no minimum
# evidence counts here any more: the analyst sets each value
# to the best the platform's own record indicates (see the
# module notes). The only number left is the review throttle
# -- a BACKSTOP cadence (events.py): the review's real trigger
# is new graded evidence landing, which runs it on the event
# with the throttle bypassed; the cadence only catches
# evidence that arrived without an event. It governs no value.
REVIEW_THROTTLE = 600      # backstop seconds between passes

SCHEMA = """
CREATE TABLE IF NOT EXISTS allocation_params(
 platform TEXT PRIMARY KEY, kelly_fraction REAL,
 max_risk_fraction REAL, group_fraction REAL, share_weight REAL,
 updated_ts REAL, version INTEGER);
CREATE TABLE IF NOT EXISTS allocation_adjustments(
 id INTEGER PRIMARY KEY, ts REAL, platform TEXT, param TEXT,
 before_value REAL, after_value REAL, evidence TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS allocation_reviews(
 id INTEGER PRIMARY KEY, ts REAL, platform TEXT, plain TEXT,
 evidence TEXT);
"""


def ensure_schema(farm):
    if getattr(farm, "_alloc_schema_done", False):
        return
    farm.db.executescript(SCHEMA)
    farm._alloc_schema_done = True


def _num(v):
    try:
        out = float(v)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _seed_fraction(farm, platform, now):
    """The prior Kelly fraction: the governor's current
    skill-based fraction for the lane (itself 0.10 at the
    floor, up to 0.25 earned). Falls back to the floor when
    the governor cannot judge."""
    try:
        from . import governor
        verdict = governor.evaluate(farm, platform, now)
        frac = _num(verdict.get("fraction"))
        if frac and frac > 0:
            return frac
    except Exception:
        pass
    return 0.10


def params_for(farm, platform, now=None, create=True):
    """This platform's current allocation parameters, seeded
    from the priors on first read. The seed row records where
    the platform started. With create=False the call is
    strictly read-only -- no schema, no seed row, no commit --
    which is the only form the pick allocator may use inside
    its one-commit batch; an unseeded platform reads as its
    priors with version 0."""
    now = time.time() if now is None else now
    if not create:
        tables = {r[0] for r in farm.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "allocation_params" not in tables:
            return {"platform": platform,
                    "kelly_fraction": _seed_fraction(
                        farm, platform, now),
                    "max_risk_fraction": PRIOR_MAX_RISK_FRACTION,
                    "group_fraction": PRIOR_GROUP_FRACTION,
                    "share_weight": PRIOR_SHARE_WEIGHT,
                    "version": 0, "updated_ts": now}
    else:
        ensure_schema(farm)
    row = farm.one("SELECT * FROM allocation_params WHERE "
                   "platform=?", (platform,))
    if row:
        return {"platform": platform,
                "kelly_fraction": float(row["kelly_fraction"]),
                "max_risk_fraction": float(row["max_risk_fraction"]),
                "group_fraction": float(row["group_fraction"]),
                "share_weight": float(row["share_weight"]),
                "version": int(row.get("version") or 1),
                "updated_ts": row.get("updated_ts")}
    seed = {"platform": platform,
            "kelly_fraction": _seed_fraction(farm, platform, now),
            "max_risk_fraction": PRIOR_MAX_RISK_FRACTION,
            "group_fraction": PRIOR_GROUP_FRACTION,
            "share_weight": PRIOR_SHARE_WEIGHT,
            "version": 1, "updated_ts": now}
    if not create:
        seed["version"] = 0
        return seed
    with farm.lock:
        was = farm.db.in_transaction
        farm.db.execute(
            "INSERT OR IGNORE INTO allocation_params(platform,"
            "kelly_fraction,max_risk_fraction,group_fraction,"
            "share_weight,updated_ts,version) VALUES(?,?,?,?,?,?,1)",
            (platform, seed["kelly_fraction"],
             seed["max_risk_fraction"], seed["group_fraction"],
             seed["share_weight"], now))
        if not was:
            farm.db.commit()
    return seed


def share_weights(farm, now=None):
    """{platform: weight} for splitting new money (a fresh
    start, or fake money added later) between the platforms.
    Equal until the analyst has evidence to move them."""
    now = time.time() if now is None else now
    return {p: params_for(farm, p, now)["share_weight"]
            for p in PLATFORMS}


def minimum_viable_size(lane, price=None, min_order_size=None):
    """The smallest size at which this trade's own fee math
    stops dominating it, from the trade's own numbers: the
    venue's own minimum order, in dollars.

    Where the venue charges a fixed minimum (coins: a $10
    minimum order; Polymarket: a minimum share count), that
    minimum IS the floor -- under it the trade cannot exist
    at all, and just above it the fixed minimum still eats
    the trade's economics, which is exactly what strangles
    a too-small account.  Where the fee is per contract
    (Kalshi), the fee drag per dollar is the same at any
    size, so the floor is one contract at its real
    fee-loaded cost -- inventing a larger floor would be a
    fixed choke of exactly the kind Joshua removed."""
    from . import ev
    platform = _platform_of_lane(lane)
    price = float(price or 0.0)
    venue = ev.venue_minimum(lane or "kalshi", price=price,
                             min_order_size=min_order_size)
    dollars = float(venue.get("dollars") or 0.0)
    if platform == "kalshi" and price and 0 < price < 1:
        # One contract at its real fee-loaded cost.
        from .money import kalshi_taker_fee
        dollars = max(dollars, price + kalshi_taker_fee(1, price))
    return round(dollars, 4)


def bound_for(params, platform_worth, min_viable, cash_left):
    """The most this one pick may use, in dollars: the learned
    per-trade bound (a fraction of the platform's own balance),
    never below the trade's minimum viable size, never above
    the platform's free cash. Returns (dollars, which_bound) so
    the refusal text can name the real cause."""
    learned = float(params["max_risk_fraction"]) \
        * float(platform_worth or 0.0)
    bound = max(learned, float(min_viable or 0.0))
    which = "learned bound" if learned >= float(min_viable or 0.0) \
        else "fee minimum"
    if cash_left is not None and bound > float(cash_left):
        bound = max(0.0, float(cash_left))
        which = "platform cash"
    return round(bound, 4), which


def campaign_bound_for(params, platform_worth, viable_minimum,
                       cash_left):
    """The learned bound for a whole coin campaign. A campaign
    is one coin's entire shared bet -- a group, not a single
    trade -- so it is bound by the platform's learned GROUP
    fraction over its own balance (never under the campaign's
    own viable minimum, never over its free cash). Each lot
    inside the campaign is still sized by the campaign engine's
    own dynamic money."""
    learned = float(params["group_fraction"]) \
        * float(platform_worth or 0.0)
    bound = max(learned, float(viable_minimum or 0.0))
    if cash_left is not None and bound > float(cash_left):
        return max(0.0, float(cash_left)), "platform cash"
    if float(viable_minimum or 0.0) >= learned:
        return bound, "campaign minimum"
    return bound, "learned bound"


def group_bound_for(params, platform_worth, already):
    """The most one event group may hold in total, in dollars:
    the learned group bound for the platform minus what the
    group already holds."""
    return round(max(0.0, float(params["group_fraction"])
                     * float(platform_worth or 0.0)
                     - float(already or 0.0)), 4)


# ------------------------------------------------------------------
# The allocation analyst: one per platform, analyzes only.
# ------------------------------------------------------------------

def _settled_since(farm, platform, since_ts):
    lanes = PLATFORM_LANES[platform]
    marks = ",".join("?" * len(lanes))
    rows = farm.q(
        "SELECT * FROM dynamic_picks WHERE lane IN (%s) AND "
        "state IN ('settled','closed') AND pnl IS NOT NULL AND "
        "COALESCE(outcome_ts, created)>? ORDER BY "
        "COALESCE(outcome_ts, created), id" % marks,
        tuple(lanes) + (since_ts,)) or []
    return rows


def _outcome_stats(rows):
    n = len(rows)
    net = sum(float(r.get("pnl") or 0) for r in rows)
    cost = 0.0
    fees = 0.0
    for r in rows:
        filled = float(r.get("filled") or 0)
        if filled and r.get("avg_price") is not None:
            cost += filled * float(r["avg_price"]) \
                + float(r.get("fee") or 0)
        else:
            cost += float(r.get("dollars") or 0)
        fees += float(r.get("fee") or 0) \
            + float(r.get("exit_fee") or 0)
    return {"n": n, "net": round(net, 4),
            "cost": round(cost, 4), "fees": round(fees, 4),
            "ret_on_cost": round(net / cost, 6) if cost > 0 else None,
            "fee_drag": round(fees / cost, 6) if cost > 0 else None}


def _pick_cost(row):
    """The money one settled pick used, counted exactly the
    way _outcome_stats counts it: fill cost plus entry fee
    when a fill is saved, else the committed dollars."""
    filled = float(row.get("filled") or 0)
    if filled and row.get("avg_price") is not None:
        return filled * float(row["avg_price"]) \
            + float(row.get("fee") or 0)
    return float(row.get("dollars") or 0)


def _pick_returns(rows):
    """Per-pick profit per dollar staked (after fees), oldest
    first -- the record the Kelly fraction is computed from."""
    out = []
    for r in rows:
        cost = _pick_cost(r)
        if cost > 0:
            out.append(float(r.get("pnl") or 0) / cost)
    return out


def _growth_optimal_multiplier(returns):
    """The stake multiplier m in [0, 1] whose compounded
    growth sum(log(1 + m * r)) over these per-dollar returns
    is highest -- the growth-optimal (Kelly) multiplier of
    the record itself. Returns None when the record carries
    no signal (no returns, or growth is flat in m, as with
    all-zero returns)."""
    if not returns:
        return None
    worst = min(returns)
    hi = 1.0
    if worst < 0:
        hi = min(hi, (1.0 / -worst) * (1.0 - 1e-9))

    def growth(m):
        total = 0.0
        for r in returns:
            term = 1.0 + m * r
            if term <= 0:
                return float("-inf")
            total += math.log(term)
        return total

    if hi <= 0:
        return None
    lo = 0.0
    gr = (math.sqrt(5.0) - 1.0) / 2.0
    c = hi - gr * (hi - lo)
    d = lo + gr * (hi - lo)
    for _ in range(200):
        if hi - lo < 1e-12:
            break
        if growth(c) < growth(d):
            lo = c
        else:
            hi = d
        c = hi - gr * (hi - lo)
        d = lo + gr * (hi - lo)
    best = (lo + hi) / 2.0
    if growth(best) <= growth(0.0) + 1e-12:
        return None
    return best


def _bound_growth(trades, bound):
    """Compounded log growth of replaying trades under a
    per-trade bound: each trade's stake is capped at bound x
    the worth standing before it, and its result scales by
    the capped share. trades: [(pnl, cost, worth_before)]."""
    total = 0.0
    for pnl, cost, worth in trades:
        if cost <= 0 or worth <= 0:
            continue
        cap = bound * worth
        scaled = pnl if cost <= cap else pnl * (cap / cost)
        term = 1.0 + scaled / worth
        if term <= 0:
            return float("-inf")
        total += math.log(term)
    return total


def _best_bound(trades, current):
    """The per-trade bound whose cap on this record would have
    compounded fastest, or None when the record cannot
    distinguish a better one (the bound in force already
    achieves the best compounding the replay finds). The grid
    is numerical resolution for the search, not a range the
    value is confined to: the answer is whichever bound the
    replay itself scores highest, and a bound already there
    is left exactly where it is."""
    if not trades:
        return None
    best_v = float("-inf")
    best_b = None
    for i in range(401):
        b = 10 ** (-4.0 + 4.0 * i / 400.0)
        v = _bound_growth(trades, b)
        if v > best_v:
            best_v = v
            best_b = b
    if best_b is None or best_v == float("-inf"):
        return None
    if _bound_growth(trades, current) >= best_v - 1e-12:
        return None
    return round(best_b, 6)


class AllocationAnalyst:
    """One platform's allocation analyst. ANALYZES ONLY: it
    reads the platform's settled allocation outcomes (what size
    was chosen, what came back after fees) and sets the
    platform's sizing parameters to the values that record
    itself indicates are best. Every adjustment is recorded
    with before/after values and the evidence behind it. It
    never picks, never sizes a live pick, and never touches
    another platform's parameters."""

    def __init__(self, farm, platform):
        if platform not in PLATFORMS:
            raise ValueError("unknown platform %r" % platform)
        self.farm = farm
        self.platform = platform
        ensure_schema(farm)

    def _adjust(self, param, before, after, evidence, reason, now):
        farm = self.farm
        farm.ex("INSERT INTO allocation_adjustments(ts, platform,"
                " param, before_value, after_value, evidence, "
                "reason) VALUES(?,?,?,?,?,?,?)",
                (now, self.platform, param, before, after,
                 json.dumps(evidence, default=str), reason))
        farm.ex("UPDATE allocation_params SET %s=?, "
                "updated_ts=?, version=COALESCE(version,1)+1 "
                "WHERE platform=?" % param, (after, now,
                                            self.platform))
        return {"param": param, "before": before, "after": after,
                "reason": reason}

    def review(self, now=None):
        now = time.time() if now is None else now
        farm = self.farm
        params = params_for(farm, self.platform, now)
        rows = _settled_since(farm, self.platform, 0.0)
        stats = _outcome_stats(rows)
        returns = _pick_returns(rows)
        adjustments = []
        evidence = {"platform": self.platform,
                    "settled": stats,
                    "params_before": {k: params[k] for k in (
                        "kelly_fraction", "max_risk_fraction",
                        "group_fraction", "share_weight")}}
        # Kelly fraction: the growth-optimal multiplier of the
        # record's own per-pick returns, set directly. It moves
        # only when that multiplier compounds better on the
        # record than the fraction in force.
        best_kelly = _growth_optimal_multiplier(returns)
        if best_kelly is not None:
            def _growth_at(m):
                total = 0.0
                for r in returns:
                    term = 1.0 + m * r
                    if term <= 0:
                        return float("-inf")
                    total += math.log(term)
                return total
            if _growth_at(best_kelly) > _growth_at(
                    float(params["kelly_fraction"])) + 1e-12:
                new = round(best_kelly, 6)
                adjustments.append(self._adjust(
                    "kelly_fraction", params["kelly_fraction"], new,
                    evidence,
                    "%s allocation review: across its %d settled "
                    "picks (net $%+.2f on $%.2f used after fees), "
                    "the stake multiplier that compounds fastest "
                    "on its own record is %.3f, so its Kelly "
                    "fraction is set %.3f -> %.3f."
                    % (self.platform.capitalize(), stats["n"],
                       stats["net"], stats["cost"],
                       best_kelly, params["kelly_fraction"], new),
                    now))
                params = dict(params, kelly_fraction=new)
        # Per-trade and group bounds: replay the record against
        # the platform's own worth trajectory (its start plus
        # its settled results, in order) and set each bound to
        # the share whose cap would have compounded fastest.
        # Without a recorded platform start the worth path is
        # unknown and the bounds stand.
        starts = None
        try:
            from . import money
            starts = money.platform_starts(farm.db)
        except Exception:
            starts = None
        start = _num((starts or {}).get(self.platform))
        if start is not None and rows:
            worth = float(start)
            trades = []
            groups = {}
            group_order = []
            for r in rows:
                cost = _pick_cost(r)
                pnl = float(r.get("pnl") or 0)
                if cost > 0:
                    trades.append((pnl, cost, worth))
                    key = r.get("group_key") or r.get("symbol") \
                        or ""
                    if key not in groups:
                        groups[key] = [0.0, 0.0, worth]
                        group_order.append(key)
                    groups[key][0] += pnl
                    groups[key][1] += cost
                worth += pnl
            new_risk = _best_bound(trades,
                                   float(params["max_risk_fraction"]))
            if new_risk is not None:
                adjustments.append(self._adjust(
                    "max_risk_fraction",
                    params["max_risk_fraction"], new_risk,
                    evidence,
                    "%s allocation review: replaying its %d "
                    "settled picks against its own balance, the "
                    "per-trade bound that compounds fastest is "
                    "%.1f%% of its balance, so the bound is set "
                    "%.1f%% -> %.1f%%."
                    % (self.platform.capitalize(), len(trades),
                       100 * new_risk,
                       100 * params["max_risk_fraction"],
                       100 * new_risk), now))
                params = dict(params, max_risk_fraction=new_risk)
            group_trades = [(groups[k][0], groups[k][1],
                             groups[k][2])
                            for k in group_order
                            if groups[k][1] > 0]
            new_group = _best_bound(
                group_trades, float(params["group_fraction"]))
            if new_group is not None:
                adjustments.append(self._adjust(
                    "group_fraction", params["group_fraction"],
                    new_group, evidence,
                    "%s allocation review: replaying its %d "
                    "settled event groups against its own "
                    "balance, the group bound that compounds "
                    "fastest is %.1f%% of its balance, so the "
                    "bound is set %.1f%% -> %.1f%%."
                    % (self.platform.capitalize(),
                       len(group_trades), 100 * new_group,
                       100 * params["group_fraction"],
                       100 * new_group), now))
                params = dict(params, group_fraction=new_group)
        plain = ("%s allocation review: %d settled picks "
                 "(net $%+.2f on $%.2f used, fees $%.2f); %s."
                 % (self.platform.capitalize(), stats["n"],
                    stats["net"], stats["cost"], stats["fees"],
                    ("adjustments: " + "; ".join(
                        "%s %.4g -> %.4g" % (a["param"], a["before"],
                                             a["after"])
                        for a in adjustments))
                    if adjustments else
                    "no parameter moved -- its record does not "
                    "indicate a better value than the ones in "
                    "force"))
        farm.ex("INSERT INTO allocation_reviews(ts, platform, "
                "plain, evidence) VALUES(?,?,?,?)",
                (now, self.platform, plain,
                 json.dumps(evidence, default=str)))
        return {"platform": self.platform, "stats": stats,
                "adjustments": adjustments, "plain": plain,
                "params": params_for(farm, self.platform, now)}


def review_all(farm, now=None, force=False):
    """Every platform's allocation analyst reviews its own
    record, then share weights are re-judged across platforms:
    a platform whose settled picks return more per dollar than
    the cross-platform average earns a larger share of new
    money, and one returning less earns a smaller share. Run
    by the history/records crew when new graded evidence lands
    (force=True on the evidence event); REVIEW_THROTTLE is the
    backstop cadence only. The analysts write parameters and
    records, never picks."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    try:
        last = float(farm.get_setting("allocation_last_review", "")
                     or 0)
    except Exception:
        last = 0.0
    if not force and now - last < REVIEW_THROTTLE:
        return {"skipped": "the allocation analysts reviewed "
                           "%.0fs ago" % (now - last)}
    farm.set_setting("allocation_last_review", str(now))
    out = {"ran": True, "ts": now, "platforms": {}}
    stats = {}
    for p in PLATFORMS:
        try:
            res = AllocationAnalyst(farm, p).review(now)
            out["platforms"][p] = res
            stats[p] = res["stats"]
        except Exception as e:
            out["platforms"][p] = {"error": "%s: %s"
                                   % (type(e).__name__, e)}
    # Share weights across platforms: each platform's best
    # average growth per trade -- the compounded growth of its
    # own record at its own growth-optimal multiplier, divided
    # by its trade count -- divided by the mean across
    # platforms. A platform whose record compounds earns a
    # larger share of new money; one whose best multiplier
    # still loses ground earns none until its record improves.
    growth = {}
    counts = {}
    for p in PLATFORMS:
        rows = _settled_since(farm, p, 0.0)
        returns = _pick_returns(rows)
        m = _growth_optimal_multiplier(returns)
        if m is None or not returns:
            continue
        counts[p] = len(returns)
        total = 0.0
        ok = True
        for r in returns:
            term = 1.0 + m * r
            if term <= 0:
                ok = False
                break
            total += math.log(term)
        if ok:
            growth[p] = total / len(returns)
    judged = [p for p in PLATFORMS if p in growth]
    if len(judged) >= 2:
        mean_g = sum(growth[p] for p in judged) / len(judged)
        if mean_g > 0:
            for p in judged:
                params = params_for(farm, p, now)
                target = round(growth[p] / mean_g, 6) \
                    if growth[p] > 0 else 0.0
                if abs(target - params["share_weight"]) >= 1e-9:
                    AllocationAnalyst(farm, p)._adjust(
                        "share_weight", params["share_weight"],
                        target,
                        {"platform": p,
                         "avg_log_growth_per_trade":
                         round(growth[p], 6),
                         "mean_avg_log_growth":
                         round(mean_g, 6),
                         "settled": counts[p]},
                        "%s allocation review: its settled picks "
                        "compound at %+.3f%% per trade at their "
                        "best stake, against a cross-platform "
                        "average of %+.3f%%, so its share of new "
                        "money is set %.2f -> %.2f."
                        % (p.capitalize(), 100 * growth[p],
                           100 * mean_g, params["share_weight"],
                           target), now)
    return out


def analyst_status(farm, now=None):
    """Plain per-platform lines for screens: the parameters in
    force and the newest adjustment's reason, if any."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    lines = []
    for p in PLATFORMS:
        params = params_for(farm, p, now)
        adj = farm.one("SELECT * FROM allocation_adjustments "
                       "WHERE platform=? AND param IN "
                       "('kelly_fraction','max_risk_fraction',"
                       "'group_fraction','share_weight') "
                       "ORDER BY ts DESC, id DESC "
                       "LIMIT 1", (p,))
        line = ("%s allocation: Kelly %.3fx, per-trade bound "
                "%.1f%% of its own balance, event-group bound "
                "%.1f%%, share of new money %.2f."
                % (p.capitalize(), params["kelly_fraction"],
                   100 * params["max_risk_fraction"],
                   100 * params["group_fraction"],
                   params["share_weight"]))
        if adj:
            line += " Last learned change: %s" % adj["reason"]
        lines.append(line)
    return lines
