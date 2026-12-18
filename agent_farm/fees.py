"""Dated venue fee presets for new strategy code. Paper only.

Source: official venue pages accessed 2026-12-15 (strategy-rebuild
FEES.md). Maker and taker are always separate; there is no flat
per-side assumption here and no default venue. A preset may only be
used with prices from its own venue -- grafting Binance.US fees onto
Coinbase prices (or the reverse) raises instead of quietly
inventing execution. Spread and slippage are not fees and are never
folded in here; the caller models them separately and says so.

Kalshi is not a spot percentage: its quadratic contract formula
lives in trading.taker_fee, named by KALSHI_FEE_VERSION below.
"""

ACCESSED = "2026-12-15"
KALSHI_FEE_VERSION = "kalshi-fee-schedule-2026-07-07-taker-0.07-M1"

# Starting tiers only: a $1,000 balance is not $1,000 of tier
# volume, and no cheaper tier is credited in advance. Bitstamp is
# listed for comparison, never as a durable default (Robinhood's
# 2027-02-01 no-new-positions notice); Crypto.com Exchange
# Delaware eligibility was not verified, and the preset says so.
PRESETS = {
    "binanceus-advanced-tier1": {
        "venue": "binanceus", "product": "Advanced spot",
        "pair_class": "Tier I (all pairs other than Tier 0)",
        "tier": "no volume requirement",
        "maker_pct": 0.00, "taker_pct": 0.02,
        "source_url": "https://www.binance.us/fees",
        "accessed": ACCESSED, "note": "Delaware supported; "
        "undiscounted rates (no BNB fee discount credited)."},
    "kraken-pro-tier1": {
        "venue": "kraken", "product": "Kraken Pro spot",
        "pair_class": "standard crypto pairs",
        "tier": "Tier 1, $0+ 30-day spot volume",
        "maker_pct": 0.40, "taker_pct": 0.80,
        "source_url": "https://support.kraken.com/articles/"
                      "cross-platform-fee-tier-changes",
        "accessed": ACCESSED, "note": "Tier 2 at $2,500+ is "
        "0.30/0.60; never applied before the volume exists."},
    "coinbase-advanced-intro": {
        "venue": "coinbase", "product": "Coinbase Advanced",
        "pair_class": "standard crypto pairs",
        "tier": "Intro, at least $0",
        "maker_pct": 0.50, "taker_pct": 0.90,
        "source_url": "https://www.coinbase.com/advanced-vip",
        "accessed": ACCESSED, "note": "Advanced 1 at $10,000 "
        "spot volume is 0.35/0.75; never applied in advance."},
    "gemini-activetrader-base": {
        "venue": "gemini", "product": "Gemini ActiveTrader",
        "pair_class": "standard crypto pairs",
        "tier": "at least $0 volume / $0 asset balance",
        "maker_pct": 0.60, "taker_pct": 1.20,
        "source_url": "https://www.gemini.com/fees/"
                      "activetrader-fee-schedule",
        "accessed": ACCESSED, "note": "Delaware available."},
    "bitstamp-standard-under10k": {
        "venue": "bitstamp", "product": "Bitstamp order book",
        "pair_class": "standard pairs",
        "tier": "under $10,000 30-day USD volume",
        "maker_pct": 0.30, "taker_pct": 0.40,
        "source_url": "https://www.bitstamp.net/fee-schedule/",
        "accessed": ACCESSED, "note": "Comparison only: no new "
        "positions from 2027-02-01 per Robinhood's notice."},
    "cryptocom-exchange-level1": {
        "venue": "cryptocom", "product": "Crypto.com Exchange",
        "pair_class": "spot, without CRO balance",
        "tier": "Level 1, under $10,000 30-day spot volume",
        "maker_pct": 0.250, "taker_pct": 0.500,
        "source_url": "https://crypto.com/exchange/document/"
                      "fees-limits",
        "accessed": ACCESSED, "note": "Delaware Exchange-specific "
        "availability was NOT verified; never a Delaware default."},
}

# Data-source strings the lanes actually stamp, mapped to the one
# venue whose fees may touch them.
SOURCE_VENUES = {
    "binanceus": "binanceus", "binance.us": "binanceus",
    "binanceus-usdt-daily": "binanceus",
    "binanceus-usd-daily": "binanceus",
    "coinbase": "coinbase", "kraken": "kraken",
    "gemini": "gemini", "bitstamp": "bitstamp",
    "cryptocom": "cryptocom",
}


def preset_version(preset_id):
    return "%s@%s" % (preset_id, PRESETS[preset_id]["accessed"])


def get_preset(preset_id, data_source=None, maker_pct=None,
               taker_pct=None):
    """One dated preset, venue-matched, with optional typed
    overrides. An override is named in the version, so a proof
    record can never pass a typed fee off as the published one."""
    if preset_id not in PRESETS:
        raise ValueError("Unknown fee preset %r; known: %s. No "
                         "fee is guessed." % (preset_id,
                                              ", ".join(sorted(PRESETS))))
    out = dict(PRESETS[preset_id], preset_id=preset_id,
               version=preset_version(preset_id))
    if data_source is not None:
        venue = SOURCE_VENUES.get(str(data_source).strip().lower())
        if venue is None:
            raise ValueError("Data source %r names no known venue, "
                             "so no fee preset may be matched to it."
                             % data_source)
        if venue != out["venue"]:
            raise ValueError(
                "Fee preset %s is %s fees, but the prices are from "
                "%s. Fees are only ever used with their own venue's "
                "spread, depth and fills." % (preset_id, out["venue"],
                                               data_source))
        out["data_source"] = data_source
    typed = []
    for key, value in (("maker_pct", maker_pct),
                       ("taker_pct", taker_pct)):
        if value is not None:
            value = float(value)
            if not 0.0 <= value < 100.0:
                raise ValueError("Typed %s %r is not a fee percent."
                                 % (key, value))
            out[key] = value
            typed.append("%s=%g" % (key, value))
    if typed:
        out["version"] += "+typed(" + ",".join(typed) + ")"
    return out


def preset_from_settings(farm, prefix, data_source=None):
    """Configurable by setting: <prefix>_fee_preset names the
    preset, <prefix>_maker_pct / <prefix>_taker_pct may type an
    override. No preset typed means None -- never a default."""
    preset_id = (farm.get_setting(prefix + "_fee_preset", "")
                 or "").strip()
    if not preset_id:
        return None

    def typed(key):
        raw = (farm.get_setting(prefix + key, "") or "").strip()
        return float(raw) if raw else None
    return get_preset(preset_id, data_source,
                      typed("_maker_pct"), typed("_taker_pct"))


def fee_fraction(preset, kind):
    """Maker or taker fee as a fraction. Anything else refuses:
    a limit order is not automatically a maker order, so the
    caller must say which event really happened."""
    if kind not in ("maker", "taker"):
        raise ValueError("Fee kind %r is not maker or taker." % kind)
    return preset[kind + "_pct"] / 100.0
