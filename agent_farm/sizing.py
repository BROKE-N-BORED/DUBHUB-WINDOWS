"""The sizing worker: one sizing authority for binary picks.

What happened (2026-12-19, pick 6406): a Polymarket pick was
sized at $91.43 -- nearly the whole of its platform's cash --
by three compounding pieces of the old sizing culture: a
five-sample calibration band taken at face value, a Kelly
fraction multiplied against the account's $1,000 allowance
instead of the platform's own cash, and a fixed invented
"unproven evidence" factor of 0.75 as the only brake.  It
settled at -$91.43 and flipped the whole book by itself.  The
aftermath was the opposite failure: learned sizing collapsed
to pennies.  Both failure modes were fixed numbers doing a
worker's job, and Joshua's governor principle forbids
replacing them with new fixed numbers of our own.

So this worker sizes from the family's own measured record,
and nothing else:

* The family record is the per-dollar returns (profit per
  dollar staked, after fees, cost counted exactly the way
  allocation._pick_cost counts it) of the family's settled
  picks on its own lane.  A per-$ proof record from the
  program's own proof book (strategy_proof_records; a record
  counts as a per-$ sizing record only when its notes say
  so, because family_evidence's per-trade campaign records
  are a different unit and are not read here) stands as the
  record whenever the live record cannot: when the family
  has no live samples yet, and -- since v2.4.12 -- when its
  live record's own lower bound is not positive, so a family
  whose live record went negative is not sealed at $0
  forever by the very stand-down that record earned.  The
  live record governs again the moment its own bound turns
  positive.  Since v2.4.18 the hand-off runs the other way
  too: when the live record's bound is at or below zero but
  the live record judges the family at least as strongly
  as the proof it would fall back to -- at least as many
  settled samples as the proof's out-of-sample count, and
  an interval half-width (mean minus bound, the estimator's
  own precision measure) no wider than the proof record's
  -- the live record governs and the family stands down on
  its own record.  A proof is a snapshot of old evidence;
  once the family's own forward record outweighs it and
  finds against it, the snapshot no longer speaks for it.
  Both comparisons are between the two records' own
  numbers; no count, bar or threshold is added.  The
  sample-size comparison is there because the width alone
  collapses for a coincident sample: two identical returns
  have zero spread and a zero-width interval at any size,
  so width by itself cannot tell two lucky points from a
  hundred measured ones -- the records' own counts can.
  A thin live record fails both comparisons by the
  estimator's own arithmetic (the t value at one degree of
  freedom is 6.31), so a pick or two of noise can never
  disarm a proof, and a decisive live record needs no
  one's permission to be decisive.
  Which record governs is a pure function of the two
  records' current numbers -- no latch, no state, no
  timer -- and at the crossing the live-governed size tends
  to $0 along with the bound itself, so the hand-off cannot
  flap between two real sizes.  Per-$ proof records are
  written by control.record_per_dollar_proof, which computes
  the bound from the replay's own per-$ sample with this
  module's estimator; no other writer's notes carry the
  marker, and a proof record whose lower bound is not
  positive governs nothing.
* The record is trusted only up to its lower bound:
  mu_adj = mean - t(0.95, n-1) * std / sqrt(n), the
  one-sided Student-t lower confidence bound of the
  family's own sample mean.  The 0.95 is the estimator's
  confidence level, not a trading constant: the t value
  comes from the sample's own degrees of freedom, so a
  thin or scattered record earns a bound at or below zero
  by its own arithmetic, and a proven record earns real
  size the same way.  A sample under two has no spread and
  no bound exists -- that is the math, not a minimum
  evidence count somebody picked.
* The pick itself contributes its fee-exact edge: with
  unit_cost = price + fee per unit, e_pick = (prob -
  unit_cost) / unit_cost is this pick's expected return
  per $1 at the lane's calibrated chance.  The trusted
  edge is the smaller of the pick's edge and the family's
  bound -- a pick may not claim more than its family's
  record supports, and a family may not lend a pick more
  than the pick's own price offers.
* Size is the binary Kelly fraction for the trusted edge,
  f = e_used / b with b = (1 - unit_cost) / unit_cost the
  net win payoff per $1, applied to the PLATFORM's own
  cash -- never the account allowance.  The only clamps
  are physical: a fraction cannot be under 0 or over 1
  (a platform cannot stake more than it holds), the share
  count is a whole number, and a size under the venue's
  own minimum is no size at all.

A stand-down is a sizing outcome, not a gate: size 0 with
the reason, carrying the record's own numbers, written on
the pick.  Every call returns the full audit dict -- the
family record, both edges, the fraction, the cash it was
judged against -- so a sized pick and a refused one alike
show exactly what they were judged on.  This module never
picks, never analyzes a market and never places anything;
it only answers "how much, and why".
"""
import math
import time

from .allocation import _pick_cost

# The marker a proof record carries in its notes when it is
# a per-$ sizing record (returns per $1 staked after fees).
# Proof records state their unit in their notes; a record
# without this marker is some other unit (family_evidence's
# are per-trade) and is never read as a sizing record.
PER_DOLLAR_MARKER = "per-$"


def _betacf(a, b, x):
    """Continued fraction for the incomplete beta function
    (the standard Numerical Recipes form)."""
    max_iter, eps, fpmin = 200, 3.0e-14, 1.0e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a, b, x):
    """The regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a)
                  - math.lgamma(b) + a * math.log(x)
                  + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _t_cdf(t, df):
    if t == 0.0:
        return 0.5
    x = df / (df + t * t)
    ib = _betainc(df / 2.0, 0.5, x)
    return 1.0 - 0.5 * ib if t > 0 else 0.5 * ib


def t_critical_95(df):
    """The one-sided Student-t 0.95 quantile for df >= 1
    degrees of freedom, pure stdlib: the t whose CDF (through
    the regularized incomplete beta function) is 0.95, found
    by bisection.  df=1 -> 6.3138, df=5 -> 2.0150, and the
    large-df limit is the normal 1.644854."""
    df = int(df)
    if df < 1:
        raise ValueError("t_critical_95 needs df >= 1, got %r"
                         % (df,))
    lo, hi = 0.0, 1.0
    while _t_cdf(hi, df) < 0.95:
        hi *= 2.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if _t_cdf(mid, df) < 0.95:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-10:
            break
    return 0.5 * (lo + hi)


def _usd(v):
    """A per-dollar figure the way the pick records state it:
    +$0.2038 / -$0.7115."""
    if v is None:
        return "no figure"
    return ("+$" if v >= 0 else "-$") + ("%.4f" % abs(v))


def _newest_proof(farm, family):
    """The newest proof record for this variant, read the way
    family_evidence reads its book: defensively, None when
    the table or the variant is not there."""
    try:
        return farm.one(
            "SELECT * FROM strategy_proof_records WHERE "
            "variant_id=? ORDER BY recorded_ts DESC, id DESC "
            "LIMIT 1", (family,))
    except Exception:
        return None


def _proof_summary(rec):
    """The proof record as the audit dict carries it -- only
    when the record is a per-$ sizing record (its notes say
    so); any other unit is not a sizing record at all."""
    if not rec:
        return None
    notes = str(rec.get("notes") or "")
    if PER_DOLLAR_MARKER not in notes:
        return None
    lb = rec.get("expectancy_lower_bound")
    exp = rec.get("expectancy_after_costs")
    return {"variant_id": rec.get("variant_id"),
            "oos_trades": int(rec.get("oos_trades") or 0),
            "expectancy_after_costs":
                None if exp is None else float(exp),
            "expectancy_lower_bound":
                None if lb is None else float(lb),
            "recorded_ts": rec.get("recorded_ts"),
            "notes": notes}


def family_record(farm, lane, family, now=None):
    """One family's measured record for sizing: its settled
    picks' per-dollar returns on its own lane, and the lower
    bound that record earns.

    The live record governs whenever its own lower bound is
    positive.  When it is not -- no live samples, a sample
    under two (no bound exists), or a bound at or below zero
    -- a per-$ proof record with a positive lower bound
    stands as the record instead (its expectancy as the
    mean, its lower bound as mu_adj, its out-of-sample trade
    count as n, no spread -- the replay already folded its
    spread into the bound), so the family can place
    proof-sized trades and rebuild a live record; the live
    record takes over again the moment its own bound turns
    positive.  One exception, since v2.4.18: a live record
    whose bound is at or below zero still governs -- and
    stands the family down -- when it judges the family at
    least as strongly as the proof does: at least as many
    settled samples as the proof's out-of-sample count, and
    an interval half-width (mean minus bound, the
    estimator's own precision measure) no wider than the
    proof record's.  The audit dict carries both half-widths
    ("live_half_width" / "proof_half_width", None when a
    side has no interval) and flags that case
    "live_overruled_proof".  Governance is a pure function
    of the two records' current numbers (the audit dict says
    which governed under "source", and carries the live
    record's own numbers under "live" either way) -- there
    is no latch or state to flap, and at the crossing the
    live-governed size tends to $0 along with the bound
    itself.  When neither record earns a size, the top-level
    numbers mirror the live record if there is one, else the
    proof record, exactly as the stand-down reasons have
    always quoted them.  mu_adj is None when no bound
    exists: a live sample under two with no proof record
    behind it, or nothing measured at all.
    """
    now = time.time() if now is None else now
    rows = []
    try:
        rows = farm.q(
            "SELECT * FROM dynamic_picks WHERE lane=? AND "
            "rule=? AND state IN ('settled','closed') AND "
            "pnl IS NOT NULL ORDER BY id", (lane, family)) or []
    except Exception:
        rows = []
    returns = []
    wins = 0
    for r in rows:
        cost = _pick_cost(r)
        if cost > 0:
            ret = float(r.get("pnl") or 0) / cost
            returns.append(ret)
            if float(r.get("pnl") or 0) > 0:
                wins += 1
    live_n = len(returns)
    proof = _proof_summary(_newest_proof(farm, family))
    live = None
    live_plain = None
    if live_n:
        n = live_n
        mean = sum(returns) / n
        live = {"n": n, "wins": wins,
                "win_rate": round(wins / n, 6),
                "mean": round(mean, 6), "std": None,
                "mu_adj": None}
        if n >= 2:
            var = sum((x - mean) ** 2 for x in returns) \
                / (n - 1)
            std = math.sqrt(var)
            mu_adj = mean - t_critical_95(n - 1) \
                * std / math.sqrt(n)
            live.update({"std": round(std, 6),
                         "mu_adj": round(mu_adj, 6)})
            live_plain = (
                "%s on %s: %d settled picks, %d wins (%.0f%%), "
                "%s a dollar after fees on average, spread "
                "%s a dollar, lower bound %s a dollar."
                % (family, lane, n, wins, 100.0 * wins / n,
                   _usd(live["mean"]), _usd(live["std"]),
                   _usd(live["mu_adj"])))
        else:
            live_plain = (
                "%s on %s: 1 settled pick (%s a dollar after "
                "fees). A sample of one has no spread, so no "
                "lower bound exists and no size is earned."
                % (family, lane, _usd(live["mean"])))
    rec = {"family": family, "lane": lane, "live_n": live_n,
           "proof": proof, "live": live, "source": "none"}
    live_bound = live["mu_adj"] if live else None
    proof_bound = proof["expectancy_lower_bound"] \
        if proof else None
    # Each record's interval half-width: how far its bound
    # sits below its mean.  The estimator put it there, so it
    # is the estimator's own statement of how precise that
    # record's estimate is -- the only precision measure the
    # v2.4.18 stand-down comparison is allowed to use.
    live_half_width = None
    if live is not None and live["mu_adj"] is not None:
        live_half_width = round(live["mean"] - live["mu_adj"],
                                6)
    proof_half_width = None
    if proof is not None \
            and proof["expectancy_after_costs"] is not None \
            and proof_bound is not None:
        proof_half_width = round(
            proof["expectancy_after_costs"] - proof_bound, 6)
    rec.update({"live_half_width": live_half_width,
                "proof_half_width": proof_half_width,
                "live_overruled_proof": False})
    if live_bound is not None and live_bound > 0:
        rec.update({"n": live["n"], "wins": live["wins"],
                    "win_rate": live["win_rate"],
                    "mean": live["mean"], "std": live["std"],
                    "mu_adj": live["mu_adj"]})
        rec["source"] = "live"
        rec["plain"] = live_plain
        return rec
    if live_bound is not None and live_bound <= 0 \
            and proof is not None and proof_bound is not None \
            and proof_bound > 0 \
            and live_half_width is not None \
            and proof_half_width is not None \
            and live_half_width <= proof_half_width \
            and live_n >= proof["oos_trades"]:
        # v2.4.18: the live record outweighs the proof --
        # at least as many samples, an interval at least as
        # narrow -- and finds against the family.  The proof
        # is a snapshot of old evidence; the family's own
        # forward record has now judged the same question
        # with at least the proof's own weight of evidence
        # and answered no, so the snapshot no longer
        # governs.  (The count comparison rides along
        # because the width alone collapses to zero for a
        # coincident sample of any size; the records' own
        # counts are what separate two lucky points from a
        # hundred measured ones.)  The family stands down
        # on its live record, and only evidence can arm it
        # again: a fresh proof record strong enough to
        # govern, or the live record's own bound turning
        # positive.
        rec.update({"n": live["n"], "wins": live["wins"],
                    "win_rate": live["win_rate"],
                    "mean": live["mean"], "std": live["std"],
                    "mu_adj": live["mu_adj"],
                    "live_overruled_proof": True})
        rec["source"] = "live"
        rec["plain"] = (
            "%s on %s stands down on its own settled record: "
            "%d settled picks, %s a dollar after fees on "
            "average, lower bound %s a dollar. Its record now "
            "outweighs its per-$ proof record -- %d settled "
            "picks against the proof's %d out-of-sample "
            "trades, and an interval %s a dollar wide against "
            "the proof's %s -- so the proof record (lower "
            "bound %s a dollar) no longer governs. Only a "
            "fresh proof record or the live record's own "
            "lower bound turning positive can arm this "
            "family again."
            % (family, lane, live_n, _usd(live["mean"]),
               _usd(live_bound), live_n, proof["oos_trades"],
               _usd(live_half_width), _usd(proof_half_width),
               _usd(proof_bound)))
        return rec
    if proof is not None and proof_bound is not None \
            and proof_bound > 0:
        rec.update({
            "n": proof["oos_trades"], "wins": None,
            "win_rate": None,
            "mean": proof["expectancy_after_costs"],
            "std": None,
            "mu_adj": proof["expectancy_lower_bound"]})
        rec["source"] = "proof"
        if not live_n:
            rec["plain"] = (
                "%s on %s: no settled picks of its own yet; "
                "it stands on its per-$ proof record: %d "
                "out-of-sample trades, %s a dollar after "
                "fees, lower bound %s a dollar."
                % (family, lane, proof["oos_trades"],
                   _usd(rec["mean"]), _usd(rec["mu_adj"])))
        else:
            if live_bound is not None:
                live_clause = (
                    "%d settled picks, %s a dollar after fees "
                    "on average, lower bound %s a dollar"
                    % (live_n, _usd(live["mean"]),
                       _usd(live_bound)))
            else:
                live_clause = (
                    "1 settled pick (%s a dollar after fees); "
                    "a sample of one has no lower bound"
                    % _usd(live["mean"]))
            rec["plain"] = (
                "%s on %s: its own settled record earns no "
                "size (%s), so it stands on its per-$ proof "
                "record: %d out-of-sample trades, %s a dollar "
                "after fees, lower bound %s a dollar. The "
                "proof record governs until the live record's "
                "own lower bound turns positive."
                % (family, lane, live_clause,
                   proof["oos_trades"], _usd(rec["mean"]),
                   _usd(rec["mu_adj"])))
        return rec
    if live is not None:
        rec.update({"n": live["n"], "wins": live["wins"],
                    "win_rate": live["win_rate"],
                    "mean": live["mean"], "std": live["std"],
                    "mu_adj": live["mu_adj"]})
        rec["plain"] = live_plain
        return rec
    if proof is not None \
            and proof["expectancy_lower_bound"] is not None:
        rec.update({
            "n": proof["oos_trades"], "wins": None,
            "win_rate": None,
            "mean": proof["expectancy_after_costs"],
            "std": None,
            "mu_adj": proof["expectancy_lower_bound"]})
        rec["source"] = "proof"
        rec["plain"] = (
            "%s on %s: no settled picks of its own yet; it "
            "stands on its per-$ proof record: %d "
            "out-of-sample trades, %s a dollar after fees, "
            "lower bound %s a dollar."
            % (family, lane, proof["oos_trades"],
               _usd(rec["mean"]), _usd(rec["mu_adj"])))
        return rec
    rec.update({"n": 0, "wins": 0, "win_rate": None,
                "mean": None, "std": None, "mu_adj": None})
    if proof is not None:
        rec["plain"] = (
            "%s on %s: no settled picks, and its per-$ proof "
            "record states no lower bound -- nothing measured "
            "to size on." % (family, lane))
    else:
        rec["plain"] = (
            "%s on %s: no graded record and no proof record "
            "-- nothing measured to size on." % (family, lane))
    return rec


def size_for(farm, *, lane, family, prob, price, fee_per_unit,
             platform_cash, min_qty=1, now=None):
    """The size for one binary pick, from its family's
    measured record and the platform's own cash.  Returns the
    full audit dict either way; a stand-down is dollars 0
    with the reason carrying the numbers it was judged on.
    """
    now = time.time() if now is None else now
    cash = float(platform_cash or 0)
    price = float(price or 0)
    fee = float(fee_per_unit or 0)
    unit_cost = price + fee
    rec = family_record(farm, lane, family, now=now)
    out = {"sized": False, "dollars": 0.0, "qty": 0,
           "fraction": 0.0, "unit_cost": round(unit_cost, 6),
           "edge_pick": None, "edge_used": None,
           "payoff_b": None, "platform_cash": cash,
           "family": rec, "reason": ""}
    if prob is None:
        out["reason"] = (
            "no calibrated chance was supplied for this pick, "
            "so there is no edge to size on")
        return out
    if unit_cost <= 0 or unit_cost >= 1:
        out["reason"] = (
            "the all-in cost is $%.4f a share (price $%.4f + "
            "fee $%.4f): a binary pays $1, so at or above $1 "
            "all-in there is no payoff to size on"
            % (unit_cost, price, fee))
        return out
    prob = float(prob)
    e_pick = (prob - unit_cost) / unit_cost
    b = (1.0 - unit_cost) / unit_cost
    out.update({"edge_pick": round(e_pick, 6),
                "payoff_b": round(b, 6)})
    mu_adj = rec["mu_adj"]
    if mu_adj is None:
        if rec["live_n"] == 0 and rec["proof"] is None:
            out["reason"] = (
                "%s on %s stands down: no graded record and "
                "no proof record -- nothing measured to size "
                "on" % (family, lane))
        else:
            out["reason"] = (
                "%s on %s stands down: %s"
                % (family, lane, rec["plain"]))
        return out
    if mu_adj <= 0:
        if rec.get("live_overruled_proof"):
            out["reason"] = rec["plain"]
            return out
        if rec["live_n"]:
            reason = (
                "%s on %s stands down on its measured record: "
                "%d settled picks, %s a dollar after fees on "
                "average, but the record's own spread (%s a "
                "dollar) puts its lower bound at %s a dollar, "
                "so no size is earned"
                % (family, lane, rec["n"], _usd(rec["mean"]),
                   _usd(rec["std"]), _usd(mu_adj)))
            proof = rec["proof"]
            if proof is not None:
                if proof["expectancy_lower_bound"] is not None:
                    reason += (
                        " Its per-$ proof record over %d "
                        "out-of-sample trades puts its lower "
                        "bound at %s a dollar, so it earns no "
                        "size either."
                        % (proof["oos_trades"],
                           _usd(proof[
                               "expectancy_lower_bound"])))
                else:
                    reason += (
                        " Its per-$ proof record states no "
                        "lower bound, so it earns no size "
                        "either.")
            out["reason"] = reason
        else:
            out["reason"] = (
                "%s on %s stands down on its measured record: "
                "its per-$ proof record over %d out-of-sample "
                "trades puts its lower bound at %s a dollar, "
                "so no size is earned"
                % (family, lane, rec["n"], _usd(mu_adj)))
        return out
    e_used = min(e_pick, mu_adj)
    out["edge_used"] = round(e_used, 6)
    if e_used <= 0:
        out["reason"] = (
            "this pick's own fee-exact edge is %s a dollar at "
            "the all-in cost of $%.4f -- not above zero, so "
            "no size is earned, whatever the family record "
            "trusts (%s a dollar)"
            % (_usd(round(e_pick, 6)), unit_cost,
               _usd(mu_adj)))
        return out
    fraction = e_used / b
    fraction = min(1.0, max(0.0, fraction))
    out["fraction"] = round(fraction, 6)
    qty = int(math.floor(fraction * cash / unit_cost))
    minimum = max(1, int(min_qty))
    if qty < minimum:
        out["reason"] = (
            "the trusted edge (%s a dollar) earns %d "
            "contract%s at $%.4f all-in on the platform's "
            "$%.2f, under the venue minimum of %d, so nothing "
            "is placed"
            % (_usd(round(e_used, 6)), qty,
               "" if qty == 1 else "s", unit_cost, cash,
               minimum))
        return out
    dollars = round(qty * unit_cost, 6)
    out.update({"sized": True, "dollars": dollars, "qty": qty})
    if rec["source"] == "live":
        basis = "%d settled picks" % rec["n"]
    elif rec["live_n"]:
        live = rec["live"] or {}
        if live.get("mu_adj") is not None:
            live_clause = ("lower bound %s a dollar"
                           % _usd(live["mu_adj"]))
        else:
            live_clause = "no lower bound (a sample of one)"
        basis = ("a per-$ proof record over %d out-of-sample "
                 "trades -- the family's own settled record "
                 "(%d picks, %s) earns no size, so the proof "
                 "record governs until the live record's own "
                 "bound turns positive"
                 % (rec["n"], rec["live_n"], live_clause))
    else:
        basis = ("a per-$ proof record over %d out-of-sample "
                 "trades" % rec["n"])
    out["reason"] = (
        "sized on the family's measured record (%s, lower "
        "bound %s a dollar): this pick's fee-exact edge is "
        "%s a dollar, trusted edge %s, Kelly fraction %.4f "
        "of the platform's $%.2f -> %d contracts, $%.2f"
        % (basis, _usd(mu_adj), _usd(round(e_pick, 6)),
           _usd(round(e_used, 6)), fraction, cash, qty,
           dollars))
    return out
