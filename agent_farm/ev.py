"""One honest probability and expected-value module. Paper only.

The real record says the market ask out-forecasts the model, so a
directional trade is never judged at the model's face value. The
probability actually used is anchored to the market: unproven
work gets a declared quarter weight on the model (the paper-test
allowance, so unproven is not $0 forever), positive evidence
more, proven most. Every expected value travels with its range --
our number, the market right, the model right -- and no lane
claims a proven edge it has not graded.

There is no arbitrary dollar floor: Kalshi's fee is proportional,
so a $1 trade pays the same fee percent as a $100 trade. The only
dollar tests are the venue's own minimum, expected value above
zero after exact fees, and at least a cent of it.

There is no set of strategy percentages for almost all trades. Each
pick is sized in picks/risk from its own chance, exact fees, book,
time, evidence, learning records, actual cash and competing picks.
"""
import math

MIN_EV_DOLLARS = 0.01


def p_used(calibrated, ask, evidence_class=None, n_markets=0):
    """(probability used, model weight), market-anchored."""
    if calibrated is None or ask is None:
        return calibrated, 0.0
    w = {"proven": 0.60, "positive_evidence": 0.40,
         "positive": 0.40}.get(evidence_class, 0.25)
    if evidence_class != "proven":
        n = max(0, int(n_markets or 0))
        w = min(w, 0.25 + 0.35 * n / (n + 200.0)) \
            if evidence_class in ("positive_evidence", "positive") \
            else 0.25
    return round(ask + w * (calibrated - ask), 6), round(w, 4)


def binary_ev(p, levels, fee_fn, haircut=0.0):
    """Exact EV over levels actually walked: [(price, qty), ...].

    fee_fn(qty, price) is the venue's exact total fee. Hold to
    settlement; an early planned sell pays spread and a second
    fee, which the caller charges as a reserve or names plainly.
    """
    contracts = sum(q for _pr, q in levels)
    fees = sum(fee_fn(q, pr) for pr, q in levels)
    cost = sum(q * pr for pr, q in levels) + fees
    ev = p * contracts - cost - haircut * contracts
    return {"p_used": p, "contracts": contracts,
            "cost": round(cost, 4), "fees": round(fees, 4),
            "win_dollars": round(contracts - cost, 4),
            "lose_dollars": round(cost, 4),
            "ev_dollars": round(ev, 4),
            "ev_pct_of_stake": round(ev / cost, 4) if cost else 0.0,
            "breakeven_prob": round(cost / contracts, 6)
            if contracts else None}


def ev_range(p, calibrated, ask, levels, fee_fn, haircut=0.0,
             weight=None, basis="settlement"):
    """The full honest record for one funded binary trade."""
    out = binary_ev(p, levels, fee_fn, haircut)
    out.update(
        calibrated_prob=calibrated, market_prob=ask,
        model_weight=weight, haircut=haircut, ev_basis=basis,
        ev_if_market_right=binary_ev(ask, levels, fee_fn,
                                     haircut)["ev_dollars"],
        ev_if_model_right=binary_ev(
            calibrated if calibrated is not None else p,
            levels, fee_fn, haircut)["ev_dollars"])
    return out


def venue_minimum(lane, price=None, min_order_size=None):
    """The venue's own minimum, never an invented dollar floor."""
    if lane in ("kalshi", "shadow-kalshi"):
        return {"contracts": 1, "dollars": round(price or 0.01, 4)}
    if lane == "polymarket":
        return {"contracts": min_order_size or 1,
                "dollars": round((min_order_size or 1)
                                 * (price or 0.01), 4)}
    if lane in ("coins", "shadow-coins", "gaps", "arb"):
        return {"contracts": None, "dollars": 10.0}
    if lane == "pairs":
        return {"contracts": 1, "dollars": 0.0}
    return {"contracts": None, "dollars": 0.50}


def worth_trading(ev_dollars):
    return ev_dollars is not None and ev_dollars >= MIN_EV_DOLLARS



def wilson(wins, n, z=1.96):
    if not n:
        return (None, None)
    phat = wins / n
    den = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / den
    half = z * math.sqrt(phat * (1 - phat) / n
                         + z * z / (4 * n * n)) / den
    return (round(max(0.0, centre - half), 4),
            round(min(1.0, centre + half), 4))


def historical(wins, losses, similarity):
    n = int(wins) + int(losses)
    low, high = wilson(wins, n)
    return {"n": n, "wins": int(wins), "losses": int(losses),
            "win_rate": round(wins / n, 4) if n >= 20 else None,
            "wilson_low": low, "wilson_high": high,
            "similarity": similarity,
            "label": ("%.0f%% (n=%d)" % (100 * wins / n, n)
                      if n >= 20 else "too few yet (n=%d)" % n)}


def coin_break_even(goal_pct, drawdown_pct):
    """Real math without inventing a coin probability."""
    goal, draw = float(goal_pct or 0), float(drawdown_pct or 0)
    if goal + draw <= 0:
        return None
    return round(draw / (goal + draw), 4)
