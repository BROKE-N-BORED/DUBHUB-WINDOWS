"""The coin regime consumer: the spot-history regime packets
finally read by the lane they were measured for.

What the packets hold (packets.py's coin_reference): 640 regime
cells measured off the ten traded coins' real hourly history
(2021-2025) -- for each coin, trend state x volatility tier x
forward horizon (1/4/24/168 hours), the cell's sample size and
its mean forward log return -- plus a per-coin, per-horizon fit
verdict judged out-of-sample against the coin's own base rate.
Until this build nothing in the program read those cells when
a campaign was judged: the fits all sat at steers=false with
no consumer path, and the campaign gate used only the scan's
own ATR-share move estimate.

What this consumer does, and what it never does:

* It classifies the live candles by the packets' OWN basis
  (recorded in the packet file as regime_basis): trend = the
  24h log return against +/-0.5 x the trailing-168h daily-
  equivalent realized volatility; volatility tier = terciles
  of the trailing-168h realized volatility over the candle
  history on hand.  Same definitions on live data as on the
  history the cells were measured from, or the cells would
  not describe the moment they are read in.
* Where the coin's regime fit for the campaign's horizon did
  NOT beat its own base rate out-of-sample (every coin fit on
  file today) and the matching cell's measured forward return
  is negative, that measured headwind is added to the cost
  hurdle the campaign's own move must clear: the counter
  direction, the same one-direction rule as the packet
  worker's negative-evidence mechanism.  The demand is the
  cell's own measured number, not a bar invented here.
* Where a fit HAS beaten its base rate out-of-sample, the
  reading is reported as proven-positive and recorded on the
  campaign -- and changes no gate.  Positive evidence is
  never inverted, and it does not ease anything either: the
  positive steering path is the calibration-fit mechanism,
  and a regime fit earns its way there by being re-issued as
  a steering fit, not by this consumer quietly loosening a
  hurdle.
* A cell whose fit is unproven and whose measured forward
  return is not negative changes nothing at all.

Every reading is returned as a plain dict so the caller can
record it on the campaign (or in the refusal) -- the evidence
a decision used is part of the decision's record.
"""
import math
import statistics

from . import packets

HORIZONS_H = (1, 4, 24, 168)
_TREND_OF_SCAN = {"UPTREND": "up", "DOWNTREND": "down",
                  "RANGE": "flat", "UNCLEAR": None}
MIN_CANDLES = 200        # 168h of vol history + the 24h trend leg


def _symbol(product):
    """'BTC-USD' (the lane's product) -> 'BTCUSDT' (the packet
    file's coin key)."""
    base = str(product or "").upper().replace("-USD", "") \
        .replace("USDT", "")
    return base + "USDT" if base else None


def live_regime(candles):
    """Classify the current moment from closed hourly candles
    by the packets' own basis.  Returns None when the candles
    on hand cannot carry the measurement (fewer than
    MIN_CANDLES, or a broken series) -- unknown means no
    reading, never an invented one."""
    closes = []
    for c in candles or []:
        try:
            closes.append(float(c["close"]))
        except Exception:
            return None
    if len(closes) < MIN_CANDLES or any(v <= 0 for v in closes):
        return None
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]

    def trailing_vol(series):
        if len(series) < 168:
            return None
        return statistics.pstdev(series[-168:])

    sd_now = trailing_vol(rets)
    if not sd_now or sd_now <= 0:
        return None
    daily_vol = sd_now * math.sqrt(24.0)
    ret24 = math.log(closes[-1] / closes[-25])
    if ret24 > 0.5 * daily_vol:
        trend = "up"
    elif ret24 < -0.5 * daily_vol:
        trend = "down"
    else:
        trend = "flat"
    # Volatility tier: terciles of the trailing-168h realized
    # vol over the history on hand, the packet basis computed
    # live.  The rolling series is sampled every 6 hours -- the
    # tier boundaries move by less than their own width at that
    # spacing, and the reading records the bounds it used.
    vols = []
    for end in range(168, len(rets) + 1, 6):
        vols.append(statistics.pstdev(rets[end - 168:end]))
    vols.sort()
    if len(vols) < 12:
        return None
    lo = vols[len(vols) // 3]
    hi = vols[(2 * len(vols)) // 3]
    tier = "low" if sd_now <= lo else ("high" if sd_now > hi
                                       else "mid")
    return {"trend": trend, "vol_tier": tier,
            "vol_168h": round(sd_now, 6),
            "daily_vol": round(daily_vol, 6),
            "ret24": round(ret24, 6),
            "tier_bounds": [round(lo, 6), round(hi, 6)],
            "candles": len(closes)}


def _nearest_horizon(hours):
    return min(HORIZONS_H, key=lambda h: abs(h - float(hours)))


def regime_cell(farm, product, trend, vol_tier, horizon_h):
    """The packet cell for this coin/moment, by the packet
    system's own fallback habit: exact trend x tier, then the
    tier-pooled cell for the trend, then None.  Cells are the
    coin_reference regime_cells measured off real history."""
    ref = packets.coin_reference(farm)
    if not ref:
        return None
    symbol = _symbol(product)
    cells = ref.get("regime_cells") or []
    horizon = _nearest_horizon(horizon_h)
    for want_tier in (vol_tier, "all"):
        for c in cells:
            if (c.get("coin") == symbol
                    and c.get("trend") == trend
                    and c.get("vol_tier") == want_tier
                    and int(c.get("horizon_h") or 0) == horizon):
                return c
    return None


def regime_fit(farm, product, horizon_h):
    """The coin's regime fit verdict at this horizon: did the
    regime model beat the coin's own base rate on the slice it
    never saw?  Read from regime_fits_by_coin, the packets'
    own judged record."""
    ref = packets.coin_reference(farm)
    if not ref:
        return None
    fits = (ref.get("regime_fits_by_coin") or {}).get(
        _symbol(product)) or ref.get("regime_fit") or {}
    per = fits.get("per_horizon") or {}
    return per.get(str(_nearest_horizon(horizon_h)))


def campaign_regime_check(farm, product, candles, horizon_hours,
                          costs_pct):
    """The consumer's one reading, for a campaign about to be
    judged: the live regime, its packet cell, the fit verdict
    at the campaign's horizon, and the extra demand (in
    percentage points of move) the measured evidence adds to
    the cost hurdle.  Returns None when no reading can be
    made (no packets, too few candles, no matching cell) --
    the caller then judges exactly as it did before this
    consumer existed.

    extra_demand_pct is the cell's measured headwind and
    nothing else: it is positive only when the fit at this
    horizon is unproven AND the cell's mean forward return is
    negative, and then it equals that shortfall.  It is never
    negative: this consumer can demand more, never less."""
    live = live_regime(candles)
    if not live:
        return None
    cell = regime_cell(farm, product, live["trend"],
                       live["vol_tier"], horizon_hours)
    if not cell:
        return None
    fit = regime_fit(farm, product, horizon_hours)
    proven = bool(fit and fit.get("beats_baseline"))
    mean_ret_pct = float(cell.get("mean_ret") or 0.0) * 100.0
    extra = 0.0
    if not proven and mean_ret_pct < 0:
        extra = -mean_ret_pct
    if proven:
        verdict = "proven_positive"
    elif extra > 0:
        verdict = "headwind"
    else:
        verdict = "unproven_neutral"
    return {"product": product, "symbol": _symbol(product),
            "trend": live["trend"], "vol_tier": live["vol_tier"],
            "horizon_h": int(cell.get("horizon_h") or 0),
            "cell_n": int(cell.get("n") or 0),
            "cell_mean_ret_pct": round(mean_ret_pct, 4),
            "cell_p_up": cell.get("p_up"),
            "fit_beats_baseline": proven,
            "fit_skill": (fit or {}).get("skill"),
            "extra_demand_pct": round(extra, 4),
            "verdict": verdict,
            "live": live,
            "plain": ("Regime record (%s, %s trend, %s vol, %dh "
                      "horizon, %s measured hours): forward "
                      "returns there averaged %+.3f%% and the "
                      "regime fit %s its base rate out-of-sample."
                      % (_symbol(product), live["trend"],
                         live["vol_tier"],
                         int(cell.get("horizon_h") or 0),
                         format(int(cell.get("n") or 0), ","),
                         mean_ret_pct,
                         "beat" if proven else "did not beat"))}
