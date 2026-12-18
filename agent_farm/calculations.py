"""Deterministic reference calculations for the crypto trading bot build pack.

Stdlib only. No network, no credentials, no orders, no I/O.

Conventions (see ../02-mathematics.md):
  * Rates are fractions: 0.01 means 1%.
  * Prices are quote currency per one base unit.
  * Timestamps, where used, are UTC milliseconds.
  * Money formulas use Decimal. Statistics use float. Production code must
    keep money in Decimal end to end and convert to float only at the
    statistics boundary.
  * Fees are canonicalised to quote currency before these functions are
    called. If an exchange charges a fee in the base asset or a third asset,
    convert it to quote at the executable price first (mathematics doc,
    section 1.3) -- these functions assume a quote-currency fee rate.

Every numeric value in docstrings, tests, and the mathematics document is an
example or a test fixture. Nothing here is a live default, a preselected
setting, or a claim about profit or performance.

Invalid inputs raise ValueError. Functions never silently clamp a value that
would make a trade look safer than it is; the one deliberate clamp
(grid_spacing) refuses, by raising, to clamp below the cost hurdle.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Iterable, Optional, Sequence

__all__ = [
    "order_notional", "vwap", "buy_cost", "buy_quantity_from_budget",
    "sell_proceeds", "break_even_price", "target_price_net_fraction",
    "target_price_absolute", "net_pnl", "net_return",
    "round_down_to_increment", "round_up_to_increment", "meets_minimums",
    "rebuy_ceiling", "cost_hurdle", "cycle_is_feasible",
    "profit_sweep", "whole_sale_sweep",
    "simple_return", "log_return", "ema", "atr", "realized_volatility",
    "spread_bps", "BookWalk", "walk_book",
    "passes_hard_gates", "weighted_score",
    "CusumState", "cusum_step",
    "OUParameters", "ou_from_ar1", "ou_zscore",
    "avellaneda_reservation_price", "avellaneda_optimal_spread",
    "grid_spacing", "inventory_skew_fraction",
    "trailing_stop_update",
    "ArbitrageEvaluation", "depth_limited_quantity", "direct_arbitrage",
    "one_leg_exposure", "evaluate_cycle", "find_negative_cycle",
    "volatility_target_size", "capped_fractional_kelly",
    "equity", "campaign_boundary_check",
    "hmm_forward_step", "KalmanState", "kalman_local_linear_trend_step",
]


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------

def _dec(value, name: str) -> Decimal:
    """Convert to Decimal exactly. Floats go through str() so 0.1 is '0.1',
    not its binary expansion; production code should pass Decimal or str."""
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not a bool")
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        result = Decimal(str(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value)
        except InvalidOperation:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from None
    else:
        raise ValueError(f"{name} must be Decimal, int, float, or str")
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def _positive(value, name: str) -> Decimal:
    result = _dec(value, name)
    if result <= 0:
        raise ValueError(f"{name} must be > 0, got {result}")
    return result


def _non_negative(value, name: str) -> Decimal:
    result = _dec(value, name)
    if result < 0:
        raise ValueError(f"{name} must be >= 0, got {result}")
    return result


def _fee_rate(value, name: str) -> Decimal:
    result = _dec(value, name)
    if result < 0 or result >= 1:
        raise ValueError(f"{name} must be a fraction in [0, 1), got {result}")
    return result


def _finite_float(value, name: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _positive_float(value, name: str) -> float:
    result = _finite_float(value, name)
    if result <= 0:
        raise ValueError(f"{name} must be > 0, got {result}")
    return result


# --------------------------------------------------------------------------
# 2. Money: notional, VWAP, cost, proceeds, break-even, targets, P&L
# --------------------------------------------------------------------------

def order_notional(price, quantity) -> Decimal:
    """Notional N = P * Q, in quote currency, before fees."""
    return _positive(price, "price") * _positive(quantity, "quantity")


def vwap(fills: Iterable[tuple]) -> Decimal:
    """Volume-weighted average price of (price, quantity) fills.

    VWAP = sum(P_i * Q_i) / sum(Q_i). Raises on an empty fill list or any
    non-positive price or quantity -- a zero-quantity 'fill' is a data bug,
    not something to average away.
    """
    total_notional = Decimal(0)
    total_quantity = Decimal(0)
    count = 0
    for price, quantity in fills:
        p = _positive(price, "fill price")
        q = _positive(quantity, "fill quantity")
        total_notional += p * q
        total_quantity += q
        count += 1
    if count == 0:
        raise ValueError("vwap needs at least one fill")
    return total_notional / total_quantity


def buy_cost(price, quantity, buy_fee_rate) -> Decimal:
    """Total quote spent buying: C = P * Q * (1 + f_b). Fee in quote."""
    p = _positive(price, "price")
    q = _positive(quantity, "quantity")
    f = _fee_rate(buy_fee_rate, "buy_fee_rate")
    return p * q * (1 + f)


def buy_quantity_from_budget(budget, price, buy_fee_rate) -> Decimal:
    """Base quantity a total quote budget buys, fee included.

    Q = B / (P * (1 + f_b)). The result still has to be rounded DOWN to the
    lot step and checked against minimums before any order (section 2.7).
    """
    b = _positive(budget, "budget")
    p = _positive(price, "price")
    f = _fee_rate(buy_fee_rate, "buy_fee_rate")
    return b / (p * (1 + f))


def sell_proceeds(price, quantity, sell_fee_rate) -> Decimal:
    """Net quote received selling: S = P * Q * (1 - f_s). Fee in quote."""
    p = _positive(price, "price")
    q = _positive(quantity, "quantity")
    f = _fee_rate(sell_fee_rate, "sell_fee_rate")
    return p * q * (1 - f)


def break_even_price(total_cost, quantity, sell_fee_rate) -> Decimal:
    """Sell price at which net proceeds exactly equal total cost.

    P_be = C / (Q * (1 - f_s)), where C is everything actually spent,
    buy fee included. Round UP to the tick before using it as a limit.
    """
    c = _positive(total_cost, "total_cost")
    q = _positive(quantity, "quantity")
    f = _fee_rate(sell_fee_rate, "sell_fee_rate")
    return c / (q * (1 - f))


def target_price_net_fraction(total_cost, quantity, sell_fee_rate,
                              net_profit_fraction) -> Decimal:
    """Sell price for a net profit of r as a fraction of TOTAL cost.

    P_t = C * (1 + r) / (Q * (1 - f_s)). r = 0.01 means net profit equal to
    1% of everything spent, buy fee included -- not 1% above the buy price.
    """
    c = _positive(total_cost, "total_cost")
    q = _positive(quantity, "quantity")
    f = _fee_rate(sell_fee_rate, "sell_fee_rate")
    r = _dec(net_profit_fraction, "net_profit_fraction")
    if r <= -1:
        raise ValueError("net_profit_fraction must be > -1")
    return c * (1 + r) / (q * (1 - f))


def target_price_absolute(total_cost, quantity, sell_fee_rate,
                          absolute_profit) -> Decimal:
    """Sell price for an absolute net profit A in quote currency.

    P_t = (C + A) / (Q * (1 - f_s)). Raises if C + A <= 0.
    """
    c = _positive(total_cost, "total_cost")
    q = _positive(quantity, "quantity")
    f = _fee_rate(sell_fee_rate, "sell_fee_rate")
    a = _dec(absolute_profit, "absolute_profit")
    if c + a <= 0:
        raise ValueError("total_cost + absolute_profit must be > 0")
    return (c + a) / (q * (1 - f))


def net_pnl(proceeds, total_cost) -> Decimal:
    """Net profit/loss in quote: proceeds - total cost, both fee-inclusive."""
    return _dec(proceeds, "proceeds") - _positive(total_cost, "total_cost")


def net_return(proceeds, total_cost) -> Decimal:
    """Net return as a fraction of total cost: (S - C) / C."""
    c = _positive(total_cost, "total_cost")
    return (_dec(proceeds, "proceeds") - c) / c


# --------------------------------------------------------------------------
# 2.7 Exchange rounding and minimums
# --------------------------------------------------------------------------

def round_down_to_increment(value, increment) -> Decimal:
    """Largest multiple of `increment` that is <= value.

    Conservative uses: buy limit price (never pay more than intended),
    order quantity (never exceed budget or holdings).
    """
    v = _non_negative(value, "value")
    inc = _positive(increment, "increment")
    return (v / inc).to_integral_value(rounding=ROUND_FLOOR) * inc


def round_up_to_increment(value, increment) -> Decimal:
    """Smallest multiple of `increment` that is >= value.

    Conservative uses: break-even and take-profit sell prices (never sell
    below the price the maths required).
    """
    v = _non_negative(value, "value")
    inc = _positive(increment, "increment")
    return (v / inc).to_integral_value(rounding=ROUND_CEILING) * inc


def meets_minimums(price, quantity, min_quantity, min_notional) -> bool:
    """True only if quantity >= min_quantity AND price*quantity >=
    min_notional. Check AFTER rounding; rounding down can break either."""
    p = _positive(price, "price")
    q = _non_negative(quantity, "quantity")
    return (q >= _non_negative(min_quantity, "min_quantity")
            and p * q >= _non_negative(min_notional, "min_notional"))


# --------------------------------------------------------------------------
# 3. Rebuy ceiling and cost hurdle
# --------------------------------------------------------------------------

def rebuy_ceiling(sell_vwap, required_drop_fraction) -> Decimal:
    """Highest rebuy price: P_ceiling = P_sell_vwap * (1 - d).

    P_sell_vwap is the ACTUAL volume-weighted price the sale filled at,
    never the intended target or a later headline price.
    """
    p = _positive(sell_vwap, "sell_vwap")
    d = _dec(required_drop_fraction, "required_drop_fraction")
    if d < 0 or d >= 1:
        raise ValueError("required_drop_fraction must be in [0, 1)")
    return p * (1 - d)


def cost_hurdle(buy_fee_rate, sell_fee_rate, min_net_fraction=0,
                slippage_fraction=0) -> Decimal:
    """Gross price rise, as a fraction of the buy price, that a full cycle
    must achieve to net at least `min_net_fraction` on total cost.

        hurdle = (1 + f_b) * (1 + r_min) / ((1 - f_s) * (1 - s)) - 1

    s is a slippage allowance: the sell is assumed to execute s below the
    reference price. With r_min = s = 0 this is the break-even rise.
    Fees compound; the hurdle is slightly more than f_b + f_s.
    """
    fb = _fee_rate(buy_fee_rate, "buy_fee_rate")
    fs = _fee_rate(sell_fee_rate, "sell_fee_rate")
    r = _dec(min_net_fraction, "min_net_fraction")
    if r <= -1:
        raise ValueError("min_net_fraction must be > -1")
    s = _dec(slippage_fraction, "slippage_fraction")
    if s < 0 or s >= 1:
        raise ValueError("slippage_fraction must be in [0, 1)")
    return (1 + fb) * (1 + r) / ((1 - fs) * (1 - s)) - 1


def cycle_is_feasible(expected_move_fraction, buy_fee_rate, sell_fee_rate,
                      min_net_fraction=0, slippage_fraction=0,
                      safety_fraction=0) -> bool:
    """True only if the measured typical move clears the cost hurdle plus an
    extra safety fraction. 'Expected' means measured (e.g. from ATR or the
    scanner's move frequency), never hoped for."""
    move = _dec(expected_move_fraction, "expected_move_fraction")
    safety = _non_negative(safety_fraction, "safety_fraction")
    hurdle = cost_hurdle(buy_fee_rate, sell_fee_rate, min_net_fraction,
                         slippage_fraction)
    return move >= hurdle + safety


# --------------------------------------------------------------------------
# 4. Profit sweep / vault
# --------------------------------------------------------------------------

def profit_sweep(net_profit, sweep_fraction) -> Decimal:
    """Quote swept to the vault from a sale: max(net_profit, 0) * w.

    A losing or flat sale sweeps exactly zero; the vault is never debited.
    """
    profit = _dec(net_profit, "net_profit")
    w = _dec(sweep_fraction, "sweep_fraction")
    if w < 0 or w > 1:
        raise ValueError("sweep_fraction must be in [0, 1]")
    return max(profit, Decimal(0)) * w


def whole_sale_sweep(proceeds, sweep_fraction) -> Decimal:
    """Variant: w of the WHOLE net proceeds. This removes trading capital
    as well as profit and shrinks the bot over time; the GUI must say so."""
    s = _non_negative(proceeds, "proceeds")
    w = _dec(sweep_fraction, "sweep_fraction")
    if w < 0 or w > 1:
        raise ValueError("sweep_fraction must be in [0, 1]")
    return s * w


# --------------------------------------------------------------------------
# 5. Returns and statistics (float from here, unless noted)
# --------------------------------------------------------------------------

def simple_return(previous, current) -> float:
    """P_t / P_{t-1} - 1."""
    return _positive_float(current, "current") / _positive_float(previous, "previous") - 1.0


def log_return(previous, current) -> float:
    """ln(P_t / P_{t-1}). Additive over time; the input to HMM/CUSUM/vol."""
    return math.log(_positive_float(current, "current")
                    / _positive_float(previous, "previous"))


def ema(values: Sequence[float], period: int) -> list[float]:
    """Exponential moving average, alpha = 2 / (period + 1), seeded with the
    first value. Returns one value per input. The seed bias decays as
    (1 - alpha)^t; do not act on the first few outputs (doc section 5.2)."""
    if not isinstance(period, int) or isinstance(period, bool) or period < 1:
        raise ValueError("period must be an int >= 1")
    vals = [_finite_float(v, "value") for v in values]
    if not vals:
        raise ValueError("ema needs at least one value")
    alpha = 2.0 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def atr(candles: Sequence[tuple], period: int) -> float:
    """Average True Range with Wilder smoothing.

    candles are (high, low, close) in time order. True range for t >= 1 is
    max(H-L, |H-C_{t-1}|, |L-C_{t-1}|). The first ATR is the plain mean of
    the first `period` true ranges; after that
    ATR = (ATR_prev * (period - 1) + TR) / period.
    Needs at least period + 1 candles. Units: quote per base (a price).
    """
    if not isinstance(period, int) or isinstance(period, bool) or period < 1:
        raise ValueError("period must be an int >= 1")
    rows = []
    for high, low, close in candles:
        h = _positive_float(high, "high")
        lo = _positive_float(low, "low")
        c = _positive_float(close, "close")
        if h < lo:
            raise ValueError("candle high must be >= low")
        rows.append((h, lo, c))
    if len(rows) < period + 1:
        raise ValueError(f"atr(period={period}) needs at least {period + 1} candles")
    true_ranges = []
    for i in range(1, len(rows)):
        h, lo, _ = rows[i]
        prev_close = rows[i - 1][2]
        true_ranges.append(max(h - lo, abs(h - prev_close), abs(lo - prev_close)))
    value = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def realized_volatility(returns: Sequence[float],
                        periods_per_year: Optional[float] = None) -> float:
    """Sample standard deviation of log returns (n - 1 denominator).

    Per-period unless periods_per_year is given, in which case it is scaled
    by sqrt(periods_per_year). Needs at least two returns. Annualising
    assumes independent periods, which crypto returns are not exactly --
    treat the annualised number as a comparison scale, not a forecast.
    """
    vals = [_finite_float(r, "return") for r in returns]
    if len(vals) < 2:
        raise ValueError("realized_volatility needs at least two returns")
    mean = sum(vals) / len(vals)
    variance = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)
    sd = math.sqrt(variance)
    if periods_per_year is not None:
        sd *= math.sqrt(_positive_float(periods_per_year, "periods_per_year"))
    return sd


def spread_bps(bid, ask) -> float:
    """Quoted spread in basis points of the mid: (ask-bid)/mid * 10_000.
    1 bp = 0.01%. Raises on a crossed or non-positive book."""
    b = _positive_float(bid, "bid")
    a = _positive_float(ask, "ask")
    if a < b:
        raise ValueError("ask must be >= bid (crossed book is bad data)")
    return (a - b) / ((a + b) / 2.0) * 10_000.0


@dataclass(frozen=True)
class BookWalk:
    filled: Decimal            # base quantity the book can actually fill
    unfilled: Decimal          # requested - filled (>= 0)
    vwap: Optional[Decimal]    # None when nothing fills
    worst_price: Optional[Decimal]
    slippage_fraction: Optional[Decimal]  # |VWAP - best| / best, >= 0


def walk_book(levels: Sequence[tuple], quantity) -> BookWalk:
    """Walk an order book side for `quantity` base units.

    `levels` are (price, available_quantity) BEST FIRST (asks ascending for
    a buy, bids descending for a sell). Levels are consumed in the order
    given; this function does not sort, because silently re-sorting would
    hide a broken feed. A thin book returns unfilled > 0 rather than
    pretending the last price extends forever.
    """
    requested = _positive(quantity, "quantity")
    remaining = requested
    notional = Decimal(0)
    filled = Decimal(0)
    worst = None
    best = None
    for price, available in levels:
        p = _positive(price, "level price")
        avail = _non_negative(available, "level quantity")
        if best is None:
            best = p
        if remaining == 0 or avail == 0:
            continue
        take = min(remaining, avail)
        notional += p * take
        filled += take
        remaining -= take
        worst = p
    if filled == 0:
        return BookWalk(Decimal(0), requested, None, None, None)
    average = notional / filled
    return BookWalk(filled, remaining, average, worst,
                    abs(average - best) / best)


# --------------------------------------------------------------------------
# 6. Scanner: hard gates first, score second
# --------------------------------------------------------------------------

def passes_hard_gates(metrics: dict, gates: dict) -> bool:
    """All-or-nothing gate check.

    `gates` maps a metric name to (minimum, maximum); either bound may be
    None. A missing metric FAILS -- absent data is not a pass. No score,
    however high, can override a failed gate: callers must check gates
    first and score only the survivors.
    """
    for name, (minimum, maximum) in gates.items():
        if name not in metrics or metrics[name] is None:
            return False
        value = _finite_float(metrics[name], name)
        if minimum is not None and value < minimum:
            return False
        if maximum is not None and value > maximum:
            return False
    return True


def weighted_score(components: dict, weights: dict) -> float:
    """Weighted mean of components already normalised to [0, 1]
    (higher = better). Weights need not sum to 1; they are normalised here.
    Raises on a component outside [0, 1], a negative weight, mismatched
    keys, or all-zero weights -- a score built on mismatched inputs is a bug
    to surface, not a number to trade on."""
    if set(components) != set(weights):
        raise ValueError("components and weights must have the same keys")
    if not components:
        raise ValueError("weighted_score needs at least one component")
    total_weight = 0.0
    total = 0.0
    for name, value in components.items():
        v = _finite_float(value, name)
        if v < 0.0 or v > 1.0:
            raise ValueError(f"component {name} must be in [0, 1], got {v}")
        w = _finite_float(weights[name], f"weight[{name}]")
        if w < 0.0:
            raise ValueError(f"weight[{name}] must be >= 0")
        total += w * v
        total_weight += w
    if total_weight == 0.0:
        raise ValueError("at least one weight must be > 0")
    return total / total_weight


# --------------------------------------------------------------------------
# 8. CUSUM change detection
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CusumState:
    positive: float   # S+ >= 0
    negative: float   # S- <= 0
    alarm: bool


def cusum_step(state: CusumState, observation: float, reference_mean: float,
               reference_sd: float, slack_k: float,
               threshold_h: float) -> CusumState:
    """One two-sided standardised CUSUM update.

        z  = (x - mu_0) / sigma_0
        S+ = max(0, S+ + z - k)
        S- = min(0, S- + z + k)
        alarm when S+ > h or S- < -h

    mu_0 and sigma_0 describe the campaign's STARTING conditions and stay
    fixed for the campaign; re-estimating them continuously would let the
    detector adapt to the very change it exists to catch. k is the slack
    (half the shift, in standard deviations, worth detecting); h sets the
    false-alarm/delay tradeoff. After an alarm the caller stops or
    reassesses -- this function does not auto-reset.
    """
    x = _finite_float(observation, "observation")
    mu = _finite_float(reference_mean, "reference_mean")
    sd = _positive_float(reference_sd, "reference_sd")
    k = _finite_float(slack_k, "slack_k")
    h = _positive_float(threshold_h, "threshold_h")
    if k < 0:
        raise ValueError("slack_k must be >= 0")
    z = (x - mu) / sd
    positive = max(0.0, state.positive + z - k)
    negative = min(0.0, state.negative + z + k)
    return CusumState(positive, negative, positive > h or negative < -h)


# --------------------------------------------------------------------------
# 10. Ornstein-Uhlenbeck from AR(1)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class OUParameters:
    phi: float             # AR(1) coefficient, 0 < phi < 1
    mu: float              # long-run mean
    theta: float           # mean-reversion speed, per unit time
    half_life: float       # ln(2) / theta, same time unit as dt
    stationary_sd: float   # long-run standard deviation of the series


def ou_from_ar1(phi: float, intercept: float, residual_sd: float,
                dt: float = 1.0) -> OUParameters:
    """Convert a fitted AR(1)  x_t = c + phi * x_{t-1} + e_t  to OU terms.

        mu = c / (1 - phi);  theta = -ln(phi) / dt
        half-life = ln(2) / theta;  stationary sd = sigma_e / sqrt(1 - phi^2)

    Raises ValueError -- the series does NOT qualify as mean-reverting --
    when phi <= 0 (oscillatory/white-noise fit, no OU reading) or phi >= 1
    (random walk or explosive). A phi very close to 1 gives a huge
    half-life and stationary sd; qualification limits on those belong to
    the scanner gates (doc section 10.3), not to silent clamping here.
    """
    phi = _finite_float(phi, "phi")
    c = _finite_float(intercept, "intercept")
    sigma_e = _positive_float(residual_sd, "residual_sd")
    dt = _positive_float(dt, "dt")
    if phi <= 0.0:
        raise ValueError(f"phi={phi} <= 0: no OU mean reversion to model")
    if phi >= 1.0:
        raise ValueError(f"phi={phi} >= 1: random walk or explosive, not mean-reverting")
    theta = -math.log(phi) / dt
    return OUParameters(
        phi=phi,
        mu=c / (1.0 - phi),
        theta=theta,
        half_life=math.log(2.0) / theta,
        stationary_sd=sigma_e / math.sqrt(1.0 - phi ** 2),
    )


def ou_zscore(value: float, params: OUParameters) -> float:
    """(x - mu) / stationary_sd. Negative = below the mean."""
    return (_finite_float(value, "value") - params.mu) / params.stationary_sd


# --------------------------------------------------------------------------
# 11. Inventory-aware grid; Avellaneda-Stoikov reference formulas
# --------------------------------------------------------------------------

def avellaneda_reservation_price(mid: float, inventory: float, gamma: float,
                                 sigma: float, time_remaining: float) -> float:
    """Original Avellaneda-Stoikov reservation price:

        r = s - q * gamma * sigma^2 * (T - t)

    s = mid price, q = inventory in base units (signed), gamma = risk
    aversion (1/quote), sigma = price volatility (quote per sqrt(time)),
    T - t = time remaining. Long inventory pulls r below mid: less eager
    to buy, more eager to sell. Reference only -- see doc section 11.2 for
    why the raw high-frequency version does not fit retail fees/latency.
    """
    s = _positive_float(mid, "mid")
    q = _finite_float(inventory, "inventory")
    g = _positive_float(gamma, "gamma")
    sig = _non_negative_float(sigma, "sigma")
    tau = _non_negative_float(time_remaining, "time_remaining")
    return s - q * g * sig ** 2 * tau


def avellaneda_optimal_spread(gamma: float, sigma: float,
                              time_remaining: float, kappa: float) -> float:
    """Original Avellaneda-Stoikov total optimal spread:

        delta_bid + delta_ask = gamma * sigma^2 * (T - t)
                                + (2 / gamma) * ln(1 + gamma / kappa)

    kappa is the order-arrival intensity decay (1/price). Retail flow gives
    no reliable kappa estimate, which is one reason the practical grid in
    section 11.3 replaces this with a cost-hurdle/volatility spacing.
    """
    g = _positive_float(gamma, "gamma")
    sig = _non_negative_float(sigma, "sigma")
    tau = _non_negative_float(time_remaining, "time_remaining")
    k = _positive_float(kappa, "kappa")
    return g * sig ** 2 * tau + (2.0 / g) * math.log(1.0 + g / k)


def _non_negative_float(value, name: str) -> float:
    result = _finite_float(value, name)
    if result < 0:
        raise ValueError(f"{name} must be >= 0, got {result}")
    return result


def grid_spacing(hurdle_fraction: float, atr_fraction: float,
                 volatility_multiplier: float, min_spacing: float,
                 max_spacing: float) -> float:
    """Practical grid spacing as a fraction of price:

        spacing = clamp(max(hurdle, m * ATR/price), min_spacing, max_spacing)

    with one refusal: if the cost hurdle itself exceeds max_spacing, this
    raises instead of clamping down. A grid tighter than its own fees loses
    money on every completed cycle; that coin does not qualify at these
    settings, and the scanner must hear about it.
    """
    hurdle = _non_negative_float(hurdle_fraction, "hurdle_fraction")
    atr_f = _non_negative_float(atr_fraction, "atr_fraction")
    m = _positive_float(volatility_multiplier, "volatility_multiplier")
    lo = _non_negative_float(min_spacing, "min_spacing")
    hi = _positive_float(max_spacing, "max_spacing")
    if lo > hi:
        raise ValueError("min_spacing must be <= max_spacing")
    if hurdle > hi:
        raise ValueError(
            f"cost hurdle {hurdle} exceeds max_spacing {hi}: coin does not qualify")
    return min(max(max(hurdle, m * atr_f), lo), hi)


def inventory_skew_fraction(inventory: float, max_inventory: float,
                            max_skew_fraction: float) -> float:
    """Bounded inventory skew applied to the grid centre, as a fraction:

        skew = -max_skew * clamp(q / q_max, -1, 1)

    Long inventory (q > 0) shifts the centre DOWN -- buy levels move away,
    sell levels move closer. Spot inventory is never negative in this bot,
    but the signed form keeps the formula honest if reused.
    """
    q = _finite_float(inventory, "inventory")
    q_max = _positive_float(max_inventory, "max_inventory")
    max_skew = _non_negative_float(max_skew_fraction, "max_skew_fraction")
    return -max_skew * max(-1.0, min(1.0, q / q_max))


# --------------------------------------------------------------------------
# 12. Trailing exit (ratchet only)
# --------------------------------------------------------------------------

def trailing_stop_update(previous_stop: Optional[float], peak_price: float,
                         atr_value: float, atr_multiplier: float) -> float:
    """ATR trailing stop that only ever moves up (for a long position).

        candidate = peak - m * ATR
        stop = max(previous_stop, candidate)

    `peak_price` is the highest price since the trail armed. A widening ATR
    must never loosen an existing stop, hence the max(). Pass
    previous_stop=None on the first update.
    """
    peak = _positive_float(peak_price, "peak_price")
    a = _non_negative_float(atr_value, "atr_value")
    m = _positive_float(atr_multiplier, "atr_multiplier")
    candidate = peak - m * a
    if previous_stop is None:
        return candidate
    return max(_finite_float(previous_stop, "previous_stop"), candidate)


# --------------------------------------------------------------------------
# 13. Direct cross-exchange arbitrage
# --------------------------------------------------------------------------

def depth_limited_quantity(buy_depth, sell_depth, buy_cash, ask,
                           buy_fee_rate, sell_inventory, max_quantity) -> Decimal:
    """Largest arbitrage quantity every constraint allows, in base units:

        min(buy book depth, sell book depth,
            cash / (ask * (1 + f_b)), coin already on the sell exchange,
            user's max quantity)

    Inventory must already sit on both exchanges; nothing here assumes a
    transfer arrives in time. Returns 0 when any constraint is 0. Round
    DOWN to both exchanges' lot steps afterwards and re-check minimums.
    """
    constraints = [
        _non_negative(buy_depth, "buy_depth"),
        _non_negative(sell_depth, "sell_depth"),
        _non_negative(sell_inventory, "sell_inventory"),
        _non_negative(max_quantity, "max_quantity"),
    ]
    cash = _non_negative(buy_cash, "buy_cash")
    a = _positive(ask, "ask")
    f = _fee_rate(buy_fee_rate, "buy_fee_rate")
    constraints.append(cash / (a * (1 + f)))
    return min(constraints)


@dataclass(frozen=True)
class ArbitrageEvaluation:
    quantity: Decimal
    buy_cost: Decimal        # quote, fee included, at the buy VWAP
    sell_proceeds: Decimal   # quote, fee included, at the sell VWAP
    net_profit: Decimal      # proceeds - cost
    executable: bool         # net_profit > safety margin, strictly


def direct_arbitrage(buy_vwap, sell_vwap, quantity, buy_fee_rate,
                     sell_fee_rate, safety_margin_quote) -> ArbitrageEvaluation:
    """Evaluate one direct arbitrage at EXECUTABLE prices.

    buy_vwap/sell_vwap must come from walking the ask/bid books for this
    quantity (walk_book), never from last/headline prices. Executable only
    when net profit strictly exceeds the user's safety margin in quote
    currency -- equality is not enough, because the books will have moved.
    """
    q = _positive(quantity, "quantity")
    cost = buy_cost(buy_vwap, q, buy_fee_rate)
    proceeds = sell_proceeds(sell_vwap, q, sell_fee_rate)
    margin = _non_negative(safety_margin_quote, "safety_margin_quote")
    profit = proceeds - cost
    return ArbitrageEvaluation(q, cost, proceeds, profit, profit > margin)


def one_leg_exposure(filled_quantity, fill_vwap, current_exit_price,
                     exit_fee_rate, side: str) -> Decimal:
    """Mark-to-market result of unwinding a one-leg fill right now.

    side='bought': the buy filled, the sell did not. Value =
        Q * P_exit * (1 - f_exit) - Q * P_fill
    side='sold': the sell filled, the buy did not. Value =
        Q * P_fill - Q * P_exit * (1 + f_exit)

    P_exit is the current executable price for the unwind (bid when long,
    ask when short of inventory), depth-walked. Fill fees already paid are
    the caller's to add; this is the price exposure. Negative = a loss if
    unwound now. This number, not hope, drives the unwind deadline.
    """
    q = _positive(filled_quantity, "filled_quantity")
    fill = _positive(fill_vwap, "fill_vwap")
    exit_price = _positive(current_exit_price, "current_exit_price")
    f = _fee_rate(exit_fee_rate, "exit_fee_rate")
    if side == "bought":
        return q * exit_price * (1 - f) - q * fill
    if side == "sold":
        return q * fill - q * exit_price * (1 + f)
    raise ValueError("side must be 'bought' or 'sold'")


# --------------------------------------------------------------------------
# 14. Graph / triangular arbitrage
# --------------------------------------------------------------------------

def evaluate_cycle(edges: Sequence[tuple]) -> float:
    """Growth factor of one conversion cycle.

    `edges` are (executable_rate, fee_rate) in cycle order, where the rate
    is units received per unit given, from the real bid or ask. Returns
    prod(rate_i * (1 - f_i)). > 1 means the loop grows money BEFORE depth,
    minimums, rounding, and safety margin -- re-pricing against the books
    (doc section 14.3) is mandatory before any order.
    """
    if not edges:
        raise ValueError("evaluate_cycle needs at least one edge")
    factor = 1.0
    for rate, fee in edges:
        r = _positive_float(rate, "rate")
        f = _finite_float(fee, "fee_rate")
        if f < 0.0 or f >= 1.0:
            raise ValueError("fee_rate must be in [0, 1)")
        factor *= r * (1.0 - f)
    return factor


def find_negative_cycle(nodes: Sequence, edges: Sequence[tuple]):
    """Bellman-Ford negative-cycle detection on -log executable rates.

    `edges` are (from_node, to_node, executable_rate, fee_rate). Edge weight
    w = -ln(rate * (1 - f)); a cycle whose weights sum below zero is a loop
    whose growth factor exceeds 1. Returns the cycle as a list of nodes
    (first node repeated at the end), or None.

    Detection is a screening step only: rates here are top-of-book, so every
    candidate cycle must be re-priced against depth, minimums, rounding,
    and a safety margin before any order (doc section 14.3).
    """
    node_list = list(nodes)
    if not node_list:
        raise ValueError("find_negative_cycle needs at least one node")
    index = {n: i for i, n in enumerate(node_list)}
    weighted = []
    for u, v, rate, fee in edges:
        if u not in index or v not in index:
            raise ValueError(f"edge endpoint not in nodes: {u!r} -> {v!r}")
        r = _positive_float(rate, "rate")
        f = _finite_float(fee, "fee_rate")
        if f < 0.0 or f >= 1.0:
            raise ValueError("fee_rate must be in [0, 1)")
        weighted.append((index[u], index[v], -math.log(r * (1.0 - f))))
    n = len(node_list)
    # Distances start at 0 for every node (a virtual source), so a negative
    # cycle anywhere in the graph is found, not only reachable ones.
    dist = [0.0] * n
    predecessor = [-1] * n
    updated = -1
    for _ in range(n):
        updated = -1
        for u, v, w in weighted:
            if dist[u] + w < dist[v] - 1e-12:
                dist[v] = dist[u] + w
                predecessor[v] = u
                updated = v
        if updated == -1:
            return None
    # `updated` was still relaxing on the nth pass: walk predecessors n
    # times to be sure of standing on the cycle, then collect it.
    node = updated
    for _ in range(n):
        node = predecessor[node]
        if node == -1:
            return None
    cycle = [node]
    cursor = predecessor[node]
    while cursor != node:
        if cursor == -1:
            return None
        cycle.append(cursor)
        cursor = predecessor[cursor]
    cycle.append(node)
    cycle.reverse()
    return [node_list[i] for i in cycle]


# --------------------------------------------------------------------------
# 15. Sizing: volatility target, capped fractional Kelly
# --------------------------------------------------------------------------

def volatility_target_size(capital: float, target_volatility: float,
                           asset_volatility: float,
                           max_fraction: float) -> float:
    """Quote size so position volatility approximates the target:

        fraction = min(sigma_target / sigma_asset, max_fraction)
        size = capital * fraction

    Both volatilities must be on the same horizon (both per-day, say).
    Wilder coin, smaller position; the hard cap always wins over the
    formula. A zero measured volatility raises -- it means stale data,
    not a risk-free coin.
    """
    cap_money = _non_negative_float(capital, "capital")
    target = _positive_float(target_volatility, "target_volatility")
    asset = _positive_float(asset_volatility, "asset_volatility")
    cap = _finite_float(max_fraction, "max_fraction")
    if cap < 0.0 or cap > 1.0:
        raise ValueError("max_fraction must be in [0, 1]")
    return cap_money * min(target / asset, cap)


def capped_fractional_kelly(win_probability: float, payoff_ratio: float,
                            kelly_fraction: float, max_fraction: float,
                            sample_size: int, min_samples: int) -> float:
    """Capped fractional Kelly for a binary win/lose approximation.

        f* = p - (1 - p) / b      (b = net win / net loss, both after fees)
        size fraction = clamp(kelly_fraction * f*, 0, max_fraction)

    Returns 0.0 -- Kelly DISABLED -- when sample_size < min_samples: an
    edge estimated from too few completed cycles is noise, and Kelly is
    famously aggressive about noise. Also 0 when f* <= 0. The caller falls
    back to volatility sizing under hard caps, never to a bigger guess.
    """
    p = _finite_float(win_probability, "win_probability")
    if p < 0.0 or p > 1.0:
        raise ValueError("win_probability must be in [0, 1]")
    b = _positive_float(payoff_ratio, "payoff_ratio")
    k = _finite_float(kelly_fraction, "kelly_fraction")
    if k < 0.0 or k > 1.0:
        raise ValueError("kelly_fraction must be in [0, 1]")
    cap = _finite_float(max_fraction, "max_fraction")
    if cap < 0.0 or cap > 1.0:
        raise ValueError("max_fraction must be in [0, 1]")
    if sample_size < 0 or min_samples < 0:
        raise ValueError("sample_size and min_samples must be >= 0")
    if sample_size < min_samples:
        return 0.0
    full_kelly = p - (1.0 - p) / b
    if full_kelly <= 0.0:
        return 0.0
    return min(k * full_kelly, cap)


# --------------------------------------------------------------------------
# 16. Equity and campaign boundaries
# --------------------------------------------------------------------------

def equity(cash, positions: Iterable[tuple]) -> Decimal:
    """Campaign/account equity in quote:

        cash + sum(Q_i * bid_i * (1 - f_s_i))

    Positions are (quantity, current_bid, sell_fee_rate) -- marked at the
    BID net of the sell fee that exiting would cost, never at last or mid.
    The vault is NOT an input: vault money is excluded from every balance
    the bot can trade or measure drawdown with. Fees already paid are
    inside `cash` because cash is the real ledger balance.
    """
    total = _dec(cash, "cash")
    for quantity, bid, sell_fee_rate in positions:
        total += (_non_negative(quantity, "position quantity")
                  * _positive(bid, "bid")
                  * (1 - _fee_rate(sell_fee_rate, "sell_fee_rate")))
    return total


def campaign_boundary_check(*, start_equity, current_equity,
                            high_water_mark, profit_goal_fraction,
                            max_drawdown_fraction,
                            max_high_water_drawdown_fraction,
                            started_ms: int, now_ms: int, max_duration_ms: int,
                            regime_valid: bool,
                            daily_pnl=0, max_daily_loss=None) -> Optional[str]:
    """Which campaign boundary, if any, has been hit.

    Returns one of 'PROFIT_GOAL', 'DRAWDOWN', 'HIGH_WATER_DRAWDOWN',
    'TIME_STOP', 'REGIME_INVALID', 'DAILY_LOSS', or None to continue.
    Checked in a fixed safety order -- daily loss and drawdowns before the
    profit goal -- so a campaign that is somehow both at goal and through
    a loss limit (stale high-water mark, bad mark) stops as a loss, loudly.

    Equities are Decimal quote amounts from equity(); fractions are of
    start equity (goal, initial drawdown) or of the high-water mark
    (high-water drawdown). Timestamps are UTC milliseconds. The
    high-water mark must be >= start equity; the caller updates it as
    max(hwm, current) on every mark.
    """
    start = _positive(start_equity, "start_equity")
    current = _dec(current_equity, "current_equity")
    hwm = _dec(high_water_mark, "high_water_mark")
    if hwm < start:
        raise ValueError("high_water_mark must be >= start_equity")
    goal = _non_negative(profit_goal_fraction, "profit_goal_fraction")
    max_dd = _non_negative(max_drawdown_fraction, "max_drawdown_fraction")
    max_hwm_dd = _non_negative(max_high_water_drawdown_fraction,
                               "max_high_water_drawdown_fraction")
    if now_ms < started_ms:
        raise ValueError("now_ms must be >= started_ms (clock problem)")
    if max_duration_ms <= 0:
        raise ValueError("max_duration_ms must be > 0")

    if max_daily_loss is not None:
        limit = _non_negative(max_daily_loss, "max_daily_loss")
        if _dec(daily_pnl, "daily_pnl") <= -limit:
            return "DAILY_LOSS"
    if current <= start * (1 - max_dd):
        return "DRAWDOWN"
    if current <= hwm * (1 - max_hwm_dd):
        return "HIGH_WATER_DRAWDOWN"
    if not regime_valid:
        return "REGIME_INVALID"
    if now_ms - started_ms >= max_duration_ms:
        return "TIME_STOP"
    if current >= start * (1 + goal):
        return "PROFIT_GOAL"
    return None


# --------------------------------------------------------------------------
# 7. HMM filtered (forward) step
# --------------------------------------------------------------------------

def hmm_forward_step(previous_probabilities: Sequence[float],
                     transition: Sequence[Sequence[float]],
                     emission_likelihoods: Sequence[float]) -> list[float]:
    """One HMM forward (filtering) update, normalised.

        predicted_j = sum_i alpha_{t-1}(i) * A[i][j]
        alpha_t(j)  = predicted_j * L_j(x_t) / sum_k predicted_k * L_k(x_t)

    This is the FILTERED probability -- data up to now only. Smoothed
    (forward-backward) probabilities use the future and are forbidden for
    live decisions and honest backtests (doc section 7.2).

    Rows of `transition` must each sum to 1 (within 1e-9); likelihoods must
    be >= 0 and not all zero. If every state gives the observation zero
    likelihood the model does not fit the data at all: this raises, and the
    supervisor must treat the market as UNCLEAR rather than guess.
    """
    alpha = [_non_negative_float(p, "probability") for p in previous_probabilities]
    n = len(alpha)
    if n == 0:
        raise ValueError("at least one state is required")
    if abs(sum(alpha) - 1.0) > 1e-9:
        raise ValueError("previous_probabilities must sum to 1")
    if len(transition) != n or any(len(row) != n for row in transition):
        raise ValueError("transition must be an n x n matrix")
    matrix = [[_non_negative_float(v, "transition probability") for v in row]
              for row in transition]
    for row in matrix:
        if abs(sum(row) - 1.0) > 1e-9:
            raise ValueError("each transition row must sum to 1")
    likelihoods = [_non_negative_float(v, "emission likelihood")
                   for v in emission_likelihoods]
    if len(likelihoods) != n:
        raise ValueError("emission_likelihoods must have one entry per state")
    predicted = [sum(alpha[i] * matrix[i][j] for i in range(n)) for j in range(n)]
    unnormalised = [predicted[j] * likelihoods[j] for j in range(n)]
    total = sum(unnormalised)
    if total == 0.0:
        raise ValueError("observation has zero likelihood in every state: "
                         "model does not fit; treat market as UNCLEAR")
    return [v / total for v in unnormalised]


# --------------------------------------------------------------------------
# 9. Kalman filter, local linear trend
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class KalmanState:
    level: float
    trend: float                 # per unit time
    covariance: tuple            # ((p00, p01), (p10, p11))


def kalman_local_linear_trend_step(state: KalmanState, observation: float,
                                   dt: float, level_noise_var: float,
                                   trend_noise_var: float,
                                   observation_var: float) -> tuple[KalmanState, float]:
    """One predict+update of a local linear trend Kalman filter.

    State x = [level, trend];  F = [[1, dt], [0, 1]];  H = [1, 0];
    Q = diag(level_noise_var, trend_noise_var) * dt;  R = observation_var.

    Returns (new_state, innovation), where innovation = observation minus
    predicted level -- the surprise, useful as a CUSUM input. Observation
    is typically log price, so level/trend are in log units (doc 9.1).
    """
    z = _finite_float(observation, "observation")
    dt = _positive_float(dt, "dt")
    q_level = _non_negative_float(level_noise_var, "level_noise_var") * dt
    q_trend = _non_negative_float(trend_noise_var, "trend_noise_var") * dt
    r = _positive_float(observation_var, "observation_var")
    (p00, p01), (p10, p11) = state.covariance

    # Predict: x = F x ; P = F P F^T + Q
    level = state.level + dt * state.trend
    trend = state.trend
    p00, p01, p10, p11 = (
        p00 + dt * (p10 + p01) + dt * dt * p11 + q_level,
        p01 + dt * p11,
        p10 + dt * p11,
        p11 + q_trend,
    )

    # Update: innovation y, its variance S = H P H^T + R, gain K = P H^T / S
    innovation = z - level
    s = p00 + r
    k0, k1 = p00 / s, p10 / s
    level += k0 * innovation
    trend += k1 * innovation
    # P = (I - K H) P, computed from the predicted covariance throughout
    p00, p01, p10, p11 = (
        (1.0 - k0) * p00,
        (1.0 - k0) * p01,
        p10 - k1 * p00,
        p11 - k1 * p01,
    )
    return KalmanState(level, trend, ((p00, p01), (p10, p11))), innovation
