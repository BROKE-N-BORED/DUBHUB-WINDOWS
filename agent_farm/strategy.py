"""Competing strategies, ranked by dollars per day after all fees.

you, 2026-12-15 18:44 EST: a dollar here and there will not cut
it -- the old plan reserved $37.86 of a $1,000 allowance, bought
about $10.88 of Bitcoin, and targeted +3% ($1.14) over 7 days on a
0.35% clearance. That plan is killed here, not resized.

Range grid / mean reversion, momentum, pullback and breakout compete
per coin and per timeframe on the saved candles; price-gap and
Kalshi binary candidates rank in the same units. Parameters are
chosen in-sample, judged out-of-sample (walk-forward, no
lookahead: a decision reads closed candles only and enters the next
candle), with both fees, spread and slippage in every trade and a
stop taken before a target when one candle hits both.

A strategy that cannot make meaningful money -- negative
out-of-sample, too few out-of-sample trades, a move that does not
clear the full cost stack, or expected dollars a day under the
meaningful bar scaled to capital -- is benched to shadow only, with
the reason recorded. Targets scale with capital and volatility and
are never a promise: when the saved data shows nothing clears fees
meaningfully, this module says exactly that, with numbers. Paper
only; no network is touched here.
"""
import math
import statistics

STRATEGIES = ("range_grid", "momentum", "pullback", "breakout")
# Labelled test bar, changeable: a slot must expect at least this
# share of the allowance a day after fees to take real paper capital.
MEANINGFUL_DAILY_FRACTION = 0.0025
MIN_OOS_TRADES = 4
PARAMS = {
    "range_grid": ({"k": 0.8, "target_atr": 1.2, "stop_atr": 1.5},
                   {"k": 1.2, "target_atr": 1.8, "stop_atr": 2.0},
                   {"k": 1.6, "target_atr": 2.5, "stop_atr": 2.5}),
    "momentum": ({"look": 6, "target_atr": 1.5, "stop_atr": 1.2},
                 {"look": 12, "target_atr": 2.5, "stop_atr": 1.8},
                 {"look": 24, "target_atr": 4.0, "stop_atr": 2.5}),
    "pullback": ({"k": 0.5, "target_atr": 1.5, "stop_atr": 1.5},
                 {"k": 1.0, "target_atr": 2.5, "stop_atr": 2.0}),
    "breakout": ({"look": 24, "target_atr": 2.0, "stop_atr": 1.5},
                 {"look": 48, "target_atr": 3.5, "stop_atr": 2.0}),
}


def cost_stack(fee_pct=0.6, spread_pct=0.05, slippage_pct=0.1,
               margin_pct=0.2):
    """Full round trip in percent: both fees, spread, slippage."""
    return {"fee_each_way_pct": fee_pct, "spread_pct": spread_pct,
            "slippage_pct": slippage_pct, "margin_pct": margin_pct,
            "round_trip_pct": round(2 * fee_pct + spread_pct
                                    + slippage_pct, 6),
            "with_margin_pct": round(2 * fee_pct + spread_pct
                                     + slippage_pct + margin_pct, 6)}


def _sma(values, n):
    return statistics.fmean(values[-n:]) if len(values) >= n else None


def _atr(candles, n=14):
    rows = candles[-(n + 1):]
    if len(rows) < 3:
        return None
    ranges = []
    for before, c in zip(rows, rows[1:]):
        ranges.append(max(c["high"] - c["low"],
                          abs(c["high"] - before["close"]),
                          abs(c["low"] - before["close"])))
    return statistics.fmean(ranges) if ranges else None


def _signal(strategy, params, past):
    """Long signal from closed candles only, or False."""
    closes = [c["close"] for c in past]
    price, atr = closes[-1], _atr(past)
    if not atr or len(past) < 55:
        return False
    sma20, sma50 = _sma(closes, 20), _sma(closes, 50)
    if strategy == "range_grid":
        return price < sma20 - params["k"] * atr and abs(sma20 - sma50) < 2.5 * atr
    if strategy == "momentum":
        look = params["look"]
        return (len(closes) > look and sma20 > sma50
                and price / closes[-1 - look] - 1 > atr / price)
    if strategy == "pullback":
        return sma20 > sma50 and price < sma20 - params["k"] * atr * 0.5
    if strategy == "breakout":
        look = params["look"]
        return (len(past) > look
                and price > max(c["high"] for c in past[-1 - look:-1]))
    return False


def simulate(candles, strategy, params, granularity, costs,
             max_bars=48, start=55, end=None):
    """Sequential non-overlapping long trades, next-candle entry.

    Return is net fraction of stake per trade: entry at the next
    candle's open plus half spread and slippage, both fees in,
    stop before target inside a candle, time exit at a close."""
    candles = list(candles or [])
    end = len(candles) if end is None else min(end, len(candles))
    fee = costs["fee_each_way_pct"] / 100.0
    slip = (costs["spread_pct"] / 2 + costs["slippage_pct"] / 2) / 100.0
    trades, i = [], max(55, start)
    while i < end - 1:
        past = candles[:i + 1]
        if not _signal(strategy, params, past):
            i += 1
            continue
        atr = _atr(past)
        entry_bar = candles[i + 1]
        entry = entry_bar["open"] * (1 + slip)
        target = entry + params["target_atr"] * atr
        stop = entry - params["stop_atr"] * atr
        # A target that does not clear the full cost stack is not a
        # trade at any size; fast timeframes die here honestly.
        if (target / entry - 1) * 100 <= costs["with_margin_pct"]:
            i += 1
            continue
        exit_price, exit_bar, why = None, None, "time"
        for j in range(i + 1, min(end, i + 1 + max_bars)):
            c = candles[j]
            if c["low"] <= stop:
                exit_price, exit_bar, why = stop, j, "stop"
                break
            if c["high"] >= target:
                exit_price, exit_bar, why = target, j, "target"
                break
        if exit_bar is None:
            exit_bar = min(end - 1, i + max_bars)
            exit_price = candles[exit_bar]["close"]
        exit_price *= (1 - slip)
        net = (exit_price * (1 - fee)) / (entry * (1 + fee)) - 1.0
        bars = max(1, exit_bar - i)
        trades.append({"entry_ts": entry_bar["ts"], "bars": bars,
                       "days": bars * granularity / 86400.0,
                       "net_fraction": round(net, 6), "why": why,
                       "entry": entry, "exit": exit_price})
        i = exit_bar + 1
    return trades


def _summary(trades, stake, span_days):
    n = len(trades)
    net = sum(t["net_fraction"] for t in trades) * stake
    equity = peak = drawdown = 0.0
    for t in trades:
        equity += t["net_fraction"] * stake
        peak = max(peak, equity)
        drawdown = min(drawdown, equity - peak)
    return {"trades": n,
            "win_rate": round(sum(t["net_fraction"] > 0
                                  for t in trades) / n, 4) if n else None,
            "net_dollars": round(net, 2),
            "dollars_per_day": round(net / span_days, 4)
            if span_days else 0.0,
            "worst_drawdown": round(drawdown, 2),
            "avg_days_held": round(statistics.fmean(
                [t["days"] for t in trades]), 4) if n else None,
            "avg_net_fraction": round(statistics.fmean(
                [t["net_fraction"] for t in trades]), 6) if n else 0.0}


def evaluate_strategy(candles, strategy, granularity, costs=None,
                      allowance=1000.0, stake=None):
    """Walk-forward: params picked on the first 60%, judged on the
    rest. Expected $/day is the out-of-sample rate shrunk for a
    small sample -- never the in-sample number."""
    costs = costs or cost_stack()
    stake = float(stake or allowance * 0.20)
    candles = sorted(candles or [], key=lambda c: c["ts"])
    split = int(len(candles) * 0.60)
    span = ((candles[-1]["ts"] - candles[0]["ts"]) / 86400.0
            if len(candles) > 1 else 0.0)
    oos_span = span * 0.40
    best = None
    for params in PARAMS[strategy]:
        inside = simulate(candles, strategy, params, granularity,
                          costs, end=split)
        score = sum(t["net_fraction"] for t in inside)
        if best is None or score > best[0]:
            best = (score, params, inside)
    _score, params, inside = best
    outside = simulate(candles, strategy, params, granularity, costs,
                       start=max(55, split))
    oos = _summary(outside, stake, oos_span)
    confidence = oos["trades"] / (oos["trades"] + 10.0)
    expected = round(oos["dollars_per_day"] * confidence, 4)
    typical = None
    if len(candles) > 25:
        typical = round(statistics.median(
            abs(candles[i]["close"] / candles[i - 1]["close"] - 1) * 100
            for i in range(1, len(candles))), 4)
    out = {"strategy": strategy, "granularity": int(granularity),
           "params": params, "candles": len(candles),
           "span_days": round(span, 3), "stake": stake,
           "costs": costs, "typical_candle_move_pct": typical,
           "in_sample": _summary(inside, stake, span * 0.60),
           "out_of_sample": oos, "confidence": round(confidence, 4),
           "expected_dollars_per_day": expected,
           "worst_loss_dollars": round(
               min([t["net_fraction"] for t in outside], default=0.0)
               * stake, 2)}
    bar = allowance * MEANINGFUL_DAILY_FRACTION
    out["meaningful_bar_dollars_per_day"] = round(bar, 2)
    if oos["trades"] < MIN_OOS_TRADES:
        out["benched"] = ("only %d out-of-sample trade(s); not "
                          "evidence yet, shadow only" % oos["trades"])
    elif oos["net_dollars"] <= 0:
        out["benched"] = ("lost $%.2f out-of-sample after all fees; "
                          "shadow only" % abs(oos["net_dollars"]))
    elif expected < bar:
        out["benched"] = ("expected $%.2f/day at $%.0f is under the "
                          "$%.2f/day meaningful bar; a dollar here "
                          "and there is benched, shadow only"
                          % (expected, allowance, bar))
    else:
        out["benched"] = None
    out["qualified"] = out["benched"] is None
    return out


def evaluate_coin(candles_by_granularity, costs=None, allowance=1000.0,
                  stake=None, strategies=STRATEGIES):
    """Every strategy x timeframe, ranked best expected $/day first.
    The shortest timeframe whose target clears costs is named; fast
    cycles that fees kill say so in their own numbers."""
    rows = []
    for granularity, candles in sorted(
            (candles_by_granularity or {}).items()):
        if len(candles or []) < 80:
            continue
        for strategy in strategies:
            rows.append(evaluate_strategy(
                candles, strategy, granularity, costs, allowance, stake))
    rows.sort(key=lambda r: (not r["qualified"],
                             -r["expected_dollars_per_day"]))
    return rows


def rank_candidates(candidates, allowance=1000.0):
    """One ranking in one unit: expected dollars a day after fees,
    risk and time tied up beside it. Capital goes to the best
    qualified, never the first scanned; benched stay shadow."""
    out = []
    for c in candidates or []:
        c = dict(c)
        if c.get("expected_dollars_per_day") is None:
            days = max(1e-6, float(c.get("days_tied_up") or 1.0))
            confidence = float(c.get("confidence", 0.5))
            c["expected_dollars_per_day"] = round(
                float(c.get("expected_dollars") or 0.0) * confidence
                / days, 4)
        bar = allowance * MEANINGFUL_DAILY_FRACTION
        if c.get("qualified") is None:
            c["qualified"] = c["expected_dollars_per_day"] >= bar
            c["benched"] = None if c["qualified"] else (
                "expected $%.2f/day is under the $%.2f/day meaningful "
                "bar at $%.0f; shadow only"
                % (c["expected_dollars_per_day"], bar, allowance))
        out.append(c)
    return sorted(out, key=lambda c: (not c["qualified"],
                                      -c["expected_dollars_per_day"]))


def target_dollars(capital, volatility_pct=None, days=1.0):
    """Plain target scaled with capital and volatility. A target,
    never a promise, and never +3% of a tiny stake over 7 days."""
    daily_vol = max(0.5, min(8.0, float(volatility_pct or 2.0)))
    fraction = min(0.04, 0.35 * daily_vol / 100.0) * math.sqrt(
        max(0.05, days))
    return {"target_dollars": round(capital * fraction, 2),
            "target_pct": round(fraction * 100, 3),
            "days": days,
            "text": ("Target $%.2f on $%.0f over about %g day(s), "
                     "scaled with capital and volatility. A target, "
                     "not a promise and not an edge claim."
                     % (capital * fraction, capital, days))}


def plain_verdict(rows, allowance=1000.0, costs=None):
    costs = costs or cost_stack()
    qualified = [r for r in rows if r.get("qualified")]
    if qualified:
        return ("%d strategy/timeframe slot(s) cleared all fees "
                "out-of-sample at $%.0f; best expected $%.2f/day "
                "(shrunk, not a promise)."
                % (len(qualified), allowance,
                   max(r["expected_dollars_per_day"] for r in qualified)))
    return ("No strategy clears fees meaningfully on the saved data "
            "at $%.0f: the round trip is %.2f%% (%.2f%% with margin) "
            "at %.2f%% a side, and every walk-forward slot was "
            "negative, too thin, or under the meaningful bar. What "
            "would change it: a lower verified fee tier, bigger "
            "moves than the saved window had, or more history "
            "proving a real edge. Gates were not lowered to "
            "manufacture profit; cash and shadow are the honest "
            "position until evidence changes."
            % (allowance, costs["round_trip_pct"],
               costs["with_margin_pct"], costs["fee_each_way_pct"]))
