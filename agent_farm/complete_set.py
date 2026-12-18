"""Complete-set (Yes+No) checking beyond one exchange, plus the
cross-platform gap scan. Paper money only; this module plans and
judges, it never places anything.

A complete set is one Yes plus one No on the SAME event: together
they settle for exactly $1 whichever side wins, so buying both is
only worth it when both executable asks + both real taker fees +
a slippage allowance stay under $1 with a safety margin to spare.
That math already exists for one exchange's own book (see
kalshi_pairs.py, which stays the wired-in path there). What lives
here is the general version:

* plan_pair -- the same whole-pair walk with the fee rule INJECTED,
  because each exchange's taker fee has a different shape and a
  fee must never be borrowed from the wrong exchange.
* polymarket_pair_plan -- plan_pair fed with that market's own
  saved fee schedule. A missing or unverified schedule means the
  fee is unknown, and an unknown fee means watch only, never a
  plan presented as if the fee were zero.
* equivalence -- the settlement-equivalence gate for pairing two
  exchanges' markets. Same asset and same threshold is NOT
  enough: the two markets must also settle in the same window
  from the same class of settlement source. Two big exchanges'
  Bitcoin markets, for example, settle off different price
  sources, so a "pair" across them can lose on BOTH legs and is
  watch-only by construction here.
* cross_platform_scan -- a pure scan over plain observations
  (no database, no network): equivalent events with a real
  executable gap after both legs' fees come back as trades;
  everything else comes back as a watch with its plain reason.

Prices used are executable asks only, never midpoints: a gap
that only exists at the mid is not a gap anyone can buy.
"""
import math
from datetime import datetime, timezone

from . import polymarket as _polymarket
from .trading import taker_fee as _kalshi_taker_fee

# Percent knobs, same spelling as the settings the existing pair
# path reads (0.2 means 0.2 percent of the two legs' cost).
DEFAULT_MARGIN_PCT = 0.0
DEFAULT_SLIP_PCT = 0.0

FEE_UNKNOWN_REASON = "fee unknown: watch only"


def _clean_asks(asks):
    """[[price, qty], ...] cheapest first, impossible levels out."""
    out = []
    for level in asks or []:
        try:
            price, qty = float(level[0]), float(level[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0.0 < price < 1.0 and qty > 0:
            out.append([price, qty])
    out.sort(key=lambda x: x[0])
    return out


def _walk(asks, qty, fee_fn):
    """Walk one side's asks for ``qty`` contracts.

    Returns (cost, fee, levels), or None when the injected fee
    rule says the fee is unknown (returns None) -- an unknown
    fee anywhere makes the whole plan unknown, never zero.
    fee_fn is called as fee_fn(price, qty_at_this_level).
    """
    cost = fee = 0.0
    left = float(qty)
    levels = []
    for price, shown in asks:
        take = min(float(shown), left)
        if take <= 0:
            continue
        level_fee = fee_fn(price, take)
        if level_fee is None:
            return None
        cost += take * price
        fee += float(level_fee)
        levels.append([price, take])
        left -= take
        if left <= 1e-12:
            break
    return cost, fee, levels


def plan_pair(yes_asks, no_asks, fee_fn, budget,
              margin_pct=DEFAULT_MARGIN_PCT, slip_pct=DEFAULT_SLIP_PCT):
    """The best whole-pair plan that really clears, or None.

    Mirrors the one-exchange pair planner's discipline: quantity
    is whole pairs only, capped by the thinner side's real depth
    and by the cash budget; every candidate size is re-walked at
    its final size (never scaled from the top price); a plan is
    returned only when asks + both fees + slippage stay under
    the $1 a pair settles for, with the margin still left over.

    ``fee_fn(price, qty) -> fee in dollars`` is injected because
    the fee forms differ per exchange; it may return None for
    "unknown", which refuses the plan.
    """
    if fee_fn is None:
        return None
    yes, no = _clean_asks(yes_asks), _clean_asks(no_asks)
    depth = int(math.floor(min(sum(q for _p, q in yes),
                               sum(q for _p, q in no)) + 1e-9))
    if depth < 1 or not budget or budget <= 0:
        return None
    slip = float(slip_pct or 0.0) / 100.0
    margin_pct_f = float(margin_pct or 0.0) / 100.0

    def at(qty):
        walked_yes = _walk(yes, qty, fee_fn)
        walked_no = _walk(no, qty, fee_fn)
        if walked_yes is None or walked_no is None:
            return None
        yc, yf, yl = walked_yes
        nc, nf, nl = walked_no
        costs = yc + nc
        slippage = slip * costs
        margin = margin_pct_f * costs
        total = costs + yf + nf + slippage
        return {"quantity": int(qty), "yes_cost": yc, "no_cost": nc,
                "yes_fee": yf, "no_fee": nf, "fees": yf + nf,
                "yes_levels": yl, "no_levels": nl,
                "yes_vwap": yc / qty, "no_vwap": nc / qty,
                "slippage": slippage, "margin": margin,
                "total": total,
                "net_after_fees": qty - costs - yf - nf,
                "net": qty - total}

    def affordable(qty):
        plan = at(qty)
        return plan is not None and plan["total"] <= budget + 1e-9

    lo, hi = 0, depth          # most whole pairs the cash covers
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if affordable(mid):
            lo = mid
        else:
            hi = mid - 1
    if lo < 1:
        return None
    sizes = {lo}
    for asks in (yes, no):
        run = 0.0
        for _p, q in asks:
            run += float(q)
            if 1 <= int(run) < lo:
                sizes.add(int(run))
    plans = [p for p in (at(q) for q in sizes) if p is not None]
    if not plans:
        return None
    best = max(plans, key=lambda r: r["net"])
    # Strict: asks + both fees + slippage + margin under $1 a pair.
    return best if best["net"] > best["margin"] + 1e-9 else None


def _book_asks(book):
    """Ask levels from a parsed order-book dict (or a raw list)."""
    if book is None:
        return []
    if isinstance(book, dict):
        return book.get("asks") or []
    return list(book)


def polymarket_pair_plan(farm, market_row, yes_book, no_book, budget,
                         margin_pct=DEFAULT_MARGIN_PCT,
                         slip_pct=DEFAULT_SLIP_PCT):
    """Plan a Yes+No pair on one two-outcome market, or watch only.

    Returns (plan_or_None, plain_reason). The fee comes from THIS
    market's own saved schedule -- the rate/exponent columns
    parse_market saved, or a raw feeSchedule dict when the row
    still carries one. A missing schedule, or a schedule whose
    fee the verified fee function cannot price, returns
    (None, 'fee unknown: watch only'): the pair may still be
    worth watching, but no plan is shown with a guessed fee.

    ``farm`` is accepted so callers pass the same handle every
    lane uses; the planning itself is pure and writes nothing.
    """
    row = market_row or {}
    schedule = row.get("feeSchedule")
    if isinstance(schedule, dict):
        rate = schedule.get("rate")
        exponent = schedule.get("exponent")
    else:
        rate = row.get("fee_rate")
        exponent = row.get("fee_exponent")
    if row.get("fees_enabled") == 0:
        rate = 0.0        # fee-free is a stated fact, not a guess
    try:
        rate = None if rate is None else float(rate)
        exponent = 1.0 if exponent is None else float(exponent)
    except (TypeError, ValueError):
        return None, FEE_UNKNOWN_REASON
    if rate is None or _polymarket.taker_fee(1, 0.5, rate, exponent) is None:
        return None, FEE_UNKNOWN_REASON

    def fee_fn(price, qty):
        return _polymarket.taker_fee(qty, price, rate, exponent)

    plan = plan_pair(_book_asks(yes_book), _book_asks(no_book),
                     fee_fn, budget, margin_pct=margin_pct,
                     slip_pct=slip_pct)
    if plan is None:
        return None, ("Both asks plus both fees and slippage do not "
                      "stay under $1 a pair at a whole-pair size "
                      "the budget covers; no plan.")
    return plan, ("Both legs planned from the shown books with this "
                  "market's own fee schedule.")


# -- settlement equivalence ----------------------------------------------

def _norm_text(value):
    return str(value or "").strip().lower()


def _same_settle_window(a, b):
    """Same settlement date/window: the same UTC calendar date,
    or timestamps within an hour of each other (a window that
    straddles midnight is still the same window)."""
    if a is None or b is None:
        return False
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if abs(a - b) <= 3600.0:
        return True
    day_a = datetime.fromtimestamp(a, timezone.utc).date()
    day_b = datetime.fromtimestamp(b, timezone.utc).date()
    return day_a == day_b


def equivalence(meta_a, meta_b):
    """(equivalent, plain_reason) for two markets' plain meta dicts.

    Meta shape: {asset, threshold, settle_ts, source_class,
    question}. Every field must PROVABLY match; anything missing
    or different is a refusal with that specific mismatch named.
    The question wording is carried for people to read and is
    deliberately NOT compared -- two exchanges word the same
    event differently, and wording was never the risk. The
    settlement source class is: Bitcoin markets on the two big
    exchanges settle off different price sources (one exchange's
    own meta says one source, the other's says another), and
    when the classes differ a cross pair can lose both legs, so
    different classes are never equivalent here.
    """
    a, b = meta_a or {}, meta_b or {}
    asset_a, asset_b = _norm_text(a.get("asset")), _norm_text(b.get("asset"))
    if not asset_a or not asset_b:
        return False, "underlying asset is not proven on both sides"
    if asset_a != asset_b:
        return False, ("different underlying assets: %s vs %s"
                       % (a.get("asset"), b.get("asset")))
    thr_a, thr_b = a.get("threshold"), b.get("threshold")
    if thr_a is None or thr_b is None:
        return False, "threshold/strike is not proven on both sides"
    try:
        same_threshold = abs(float(thr_a) - float(thr_b)) <= 1e-9
    except (TypeError, ValueError):
        same_threshold = str(thr_a) == str(thr_b)
    if not same_threshold:
        return False, ("different thresholds/strikes: %s vs %s"
                       % (thr_a, thr_b))
    if not _same_settle_window(a.get("settle_ts"), b.get("settle_ts")):
        return False, ("different settlement dates/windows: %s vs %s"
                       % (a.get("settle_ts"), b.get("settle_ts")))
    src_a, src_b = _norm_text(a.get("source_class")), \
        _norm_text(b.get("source_class"))
    if not src_a or not src_b:
        return False, ("settlement source is not proven on both "
                       "sides: %s vs %s"
                       % (a.get("source_class"), b.get("source_class")))
    if src_a != src_b:
        return False, ("different settlement sources: %s vs %s -- "
                       "the two markets can settle differently, "
                       "so a pair across them is not a complete set"
                       % (a.get("source_class"), b.get("source_class")))
    return True, ("same asset, same threshold, same settlement "
                  "window and same settlement source class")


# -- the cross-platform scan (pure) ---------------------------------------

def _default_fee_fn(obs):
    """The fee rule for one observation when the caller injected
    none, keyed by its platform. None means honestly unknown."""
    platform = obs.get("platform")
    if platform == "kalshi":
        return lambda price, qty: _kalshi_taker_fee(qty, price)
    if platform == "polymarket":
        rate, exponent = obs.get("fee_rate"), obs.get("fee_exponent")
        if rate is None:
            return None
        exponent = 1.0 if exponent is None else exponent
        return lambda price, qty: _polymarket.taker_fee(
            qty, price, rate, exponent)
    return None     # predictit and anything else: fee not verified


def _settle_group_key(obs):
    ts = obs.get("settle_ts")
    day = None
    if ts is not None:
        try:
            day = datetime.fromtimestamp(
                float(ts), timezone.utc).date().isoformat()
        except (TypeError, ValueError, OSError):
            day = str(ts)
    asset = obs.get("asset")
    return (str(asset).strip().upper() if asset else None,
            obs.get("threshold"), day)


def _meta_of(obs):
    return {"asset": obs.get("asset"), "threshold": obs.get("threshold"),
            "settle_ts": obs.get("settle_ts"),
            "source_class": obs.get("source_class"),
            "question": obs.get("question") or obs.get("name")}


def cross_platform_scan(observations, fee_fns=None,
                        margin_pct=DEFAULT_MARGIN_PCT,
                        slip_pct=DEFAULT_SLIP_PCT):
    """Scan plain observations for cross-platform complete sets.

    Pure: no database writes, no network. Observations are dicts
    {platform, market_key, asset, threshold, settle_ts,
    source_class, yes_ask, no_ask, yes_bid, no_bid, fee_known,
    ts} (bids are carried for context; only asks are ever priced,
    because only an ask is executable). Optional depth fields
    yes_ask_qty / no_ask_qty size a route; without shown depth a
    route is sized at 1 contract, the only size a bare top price
    can honestly support.

    ``fee_fns`` optionally injects {platform: fee_fn(price, qty)}
    rules; without it, each platform's own verified fee form is
    used and a platform with no verified fee (or an observation
    marked fee_known=False) is watch-only.

    Returns a list of {kind: 'trade'|'watch', reason, legs,
    expected_net}. A 'trade' is the better of the two routes
    (Yes on one side + No on the other, either way round) when it
    clears both legs' fees, slippage and the margin.
    """
    groups = {}
    for obs in observations or []:
        if isinstance(obs, dict) and obs.get("platform"):
            groups.setdefault(_settle_group_key(obs), []).append(obs)
    out = []
    for key in sorted(groups, key=lambda k: str(k)):
        obs_list = groups[key]
        for i in range(len(obs_list)):
            for j in range(i + 1, len(obs_list)):
                a, b = obs_list[i], obs_list[j]
                if a.get("platform") == b.get("platform"):
                    continue
                out.append(_scan_pair(a, b, fee_fns,
                                      margin_pct, slip_pct))
    return out


def _scan_pair(a, b, fee_fns, margin_pct, slip_pct):
    pair_label = "%s / %s" % (a.get("market_key"), b.get("market_key"))
    ok, reason = equivalence(_meta_of(a), _meta_of(b))
    if not ok:
        return {"kind": "watch", "reason": reason, "legs": [],
                "expected_net": None, "markets": pair_label}
    fee_fn = {}
    for obs in (a, b):
        platform = obs.get("platform")
        if obs.get("fee_known") is False:
            return {"kind": "watch",
                    "reason": "fee unknown on %s: watch only" % platform,
                    "legs": [], "expected_net": None,
                    "markets": pair_label}
        fn = (fee_fns or {}).get(platform) if fee_fns is not None \
            else _default_fee_fn(obs)
        if fn is None:
            return {"kind": "watch",
                    "reason": "fee unknown on %s: watch only" % platform,
                    "legs": [], "expected_net": None,
                    "markets": pair_label}
        fee_fn[platform] = fn
    routes = []
    for yes_obs, no_obs in ((a, b), (b, a)):
        yes_ask, no_ask = yes_obs.get("yes_ask"), no_obs.get("no_ask")
        if yes_ask is None or no_ask is None:
            continue    # mid-only or one-sided: nothing executable
        qty = 1.0
        shown = [yes_obs.get("yes_ask_qty"), no_obs.get("no_ask_qty")]
        if all(v is not None for v in shown):
            qty = min(float(shown[0]), float(shown[1]))
        if qty < 1:
            continue    # whole contracts only
        qty = float(int(qty))
        yes_fee = fee_fn[yes_obs["platform"]](float(yes_ask), qty)
        no_fee = fee_fn[no_obs["platform"]](float(no_ask), qty)
        if yes_fee is None or no_fee is None:
            return {"kind": "watch",
                    "reason": FEE_UNKNOWN_REASON, "legs": [],
                    "expected_net": None, "markets": pair_label}
        cost = qty * (float(yes_ask) + float(no_ask))
        slippage = float(slip_pct or 0.0) / 100.0 * cost
        margin = float(margin_pct or 0.0) / 100.0 * cost
        net = qty - cost - float(yes_fee) - float(no_fee) - slippage
        routes.append((net, margin, [
            {"platform": yes_obs["platform"],
             "market_key": yes_obs.get("market_key"), "side": "yes",
             "price": float(yes_ask), "qty": qty,
             "fee": float(yes_fee)},
            {"platform": no_obs["platform"],
             "market_key": no_obs.get("market_key"), "side": "no",
             "price": float(no_ask), "qty": qty,
             "fee": float(no_fee)}]))
    if not routes:
        return {"kind": "watch",
                "reason": ("no executable asks on both legs (a mid "
                           "price is not a price anyone can buy): "
                           "watch only"),
                "legs": [], "expected_net": None,
                "markets": pair_label}
    net, margin, legs = max(routes, key=lambda r: r[0])
    if net > margin + 1e-9:
        return {"kind": "trade",
                "reason": ("equivalent events and the two asks plus "
                           "both fees clear $1 a pair"),
                "legs": legs, "expected_net": net,
                "markets": pair_label}
    return {"kind": "watch",
            "reason": ("the gap does not clear both legs' fees, "
                       "slippage and margin; watch only"),
            "legs": legs, "expected_net": net, "markets": pair_label}
