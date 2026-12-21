"""Measured evidence against a whole strategy family, carried
in the program's own proof record -- and the stand-down it
earns.

What happened (2026-12-20): DUBHUB's money-path work ran the
coin lane's own campaign engine (spot.py's classify /
make_campaign / advance, unmodified) causally over five years
of real hourly history -- Binance, ten coins, the split
declared before the run (earliest 70% fitted nothing, the
latest 30% judged once), the program's own Coinbase fee
preset.  The family the live lane opens campaigns on,
TREND_PULLBACK, lost on the held-out slice: 455 closed trades,
-$1.67 a trade after fees, still -$1.71 a trade with its best
trade removed, every one of the ten coins negative, $812.16
of fees paid against about +$52 gross.  The train slice
agreed (1,036 trades, -$1.64 a trade).  That is a proven
negative family record by the house standard (control.py:
expectancy at or below zero over at least
PROVEN_NEGATIVE_MIN_TRADES out-of-sample trades).

A program that keeps opening campaigns on a family its own
record proves negative is broken, so the record goes where
the program keeps strategy evidence: strategy_registry +
strategy_proof_records (control.py), one proof record per
coin variant, imported once by the history/records pass --
the same import discipline as the packets, and the same
newest-record-wins rule as every other proof in the book.

The stand-down is evidence, not a switch:

* Nothing here is a setting, a toggle, a cap or a timer.  The
  campaign opening path consults the newest proof record for
  the coin's exact variant; while that record is a family
  record with proven-negative numbers, the campaign is
  refused and the refusal names the measured expectancy and
  the trade count.
* It lifts by itself: a newer proof record for the variant
  -- a re-test in this same series, or any newer record the
  program's own review machinery writes -- whose expectancy
  is positive ends the stand-down.  No human flips anything
  back on; the evidence is the only key, in both directions.
* The coins lane itself stays alive: scans, regime readings,
  the arbitrage watch and the records all keep running.
  Only opening a new campaign on the proven-negative family
  stands down.

The numbers below are the Test A record exactly as measured
(~/workspace/dubhub-money-path/test-a/test_a_results.json);
nothing is rounded into a better story.  A lower bound the
replay did not report stays None, per record_proof's own
rule.
"""
import hashlib
import time
from pathlib import Path

from .control import (PROVEN_NEGATIVE_MIN_TRADES, coin_variant_id,
                      ensure_schema, record_proof, register_variant)
from .fees import get_preset

STRATEGY = "TREND_PULLBACK"
TIMEFRAME = "1h"
LANE = "coins"

# The evidence series: every record this module (or a future
# re-test of the same family) writes carries a snapshot id
# under this prefix, so the family's own word can be told
# apart from any other record in the book.
SERIES = "campaign-family:"
TEST_A_SNAPSHOT = SERIES + "test-a-binance-hourly-2021-2025"
TEST_A_MEASURED = "2026-12-20"

PRODUCTS = ("BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD",
            "DOGE-USD", "ADA-USD", "AVAX-USD", "LINK-USD",
            "LTC-USD", "BCH-USD")

# The Test A record, per coin: the held-out (test) slice's
# closed trades, expectancy per trade after the program's own
# fees, net, expectancy with the best trade removed, worst
# trade and fees; the train slice's trades and expectancy
# beside them (the train agreed everywhere -- that agreement
# is part of the evidence).
TEST_A = {
    "BTC": {"test": {"trades": 33, "expectancy": -1.2136,
                     "net": -40.05, "ex_best": -1.315,
                     "worst": -3.521, "fees": 59.04},
            "train": {"trades": 85, "expectancy": -1.7794}},
    "ETH": {"test": {"trades": 46, "expectancy": -1.6901,
                     "net": -77.74, "ex_best": -1.7849,
                     "worst": -5.3207, "fees": 82.10},
            "train": {"trades": 105, "expectancy": -1.7718}},
    "SOL": {"test": {"trades": 48, "expectancy": -2.0130,
                     "net": -96.62, "ex_best": -2.1327,
                     "worst": -5.8728, "fees": 85.53},
            "train": {"trades": 128, "expectancy": -1.4070}},
    "XRP": {"test": {"trades": 39, "expectancy": -1.0969,
                     "net": -42.78, "ex_best": -1.3443,
                     "worst": -5.3475, "fees": 69.82},
            "train": {"trades": 92, "expectancy": -1.6052}},
    "DOGE": {"test": {"trades": 46, "expectancy": -2.2142,
                      "net": -101.85, "ex_best": -2.3636,
                      "worst": -6.116, "fees": 81.88},
             "train": {"trades": 86, "expectancy": -1.5738}},
    "ADA": {"test": {"trades": 44, "expectancy": -1.4564,
                     "net": -64.08, "ex_best": -1.9008,
                     "worst": -6.2085, "fees": 78.62},
            "train": {"trades": 95, "expectancy": -1.7661}},
    "AVAX": {"test": {"trades": 41, "expectancy": -1.6365,
                      "net": -67.10, "ex_best": -1.8167,
                      "worst": -5.87, "fees": 73.20},
             "train": {"trades": 111, "expectancy": -1.5236}},
    "LINK": {"test": {"trades": 61, "expectancy": -1.8473,
                      "net": -112.68, "ex_best": -1.9499,
                      "worst": -6.9028, "fees": 108.79},
             "train": {"trades": 117, "expectancy": -1.6248}},
    "LTC": {"test": {"trades": 39, "expectancy": -1.3072,
                     "net": -50.98, "ex_best": -1.4731,
                     "worst": -5.1951, "fees": 69.74},
            "train": {"trades": 112, "expectancy": -1.8695}},
    "BCH": {"test": {"trades": 58, "expectancy": -1.8327,
                     "net": -106.30, "ex_best": -1.918,
                     "worst": -5.8492, "fees": 103.44},
            "train": {"trades": 105, "expectancy": -1.5167}},
}
POOLED_TEST = {"trades": 455, "expectancy": -1.6707,
               "net": -760.18, "ex_best": -1.7133,
               "fees": 812.16}
POOLED_TRAIN = {"trades": 1036, "expectancy": -1.6371,
                "net": -1696.05}
# The held-out window the $/day figures divide by: the test
# slice runs 2024-06-10 to 2025-12-01 on the bar record.
TEST_WINDOW_DAYS = 538.29


def _code_hash():
    """The tested thing, hashed the way shadow.py hashes its
    own: the engine module plus the fee schedule it ran
    under."""
    h = hashlib.sha256()
    for name in ("spot.py", "fees.py"):
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()


def _fee_version():
    return get_preset("coinbase-advanced-intro",
                      "coinbase")["version"]


def variant_for(product):
    return coin_variant_id(product, STRATEGY, TIMEFRAME)


def _notes(product):
    coin = product.replace("-USD", "")
    t, tr = TEST_A[coin]["test"], TEST_A[coin]["train"]
    return (
        "Test A (%s): the program's own TREND_PULLBACK "
        "campaign engine (spot.py classify/make_campaign/"
        "advance, unmodified) run causally on Binance hourly "
        "history 2021-2025, split declared before the run "
        "(earliest 70%% train, latest 30%% judged once), the "
        "program's own Coinbase fees, $100 campaigns. This "
        "coin, held out: %d closed trades, $%.4f a trade after "
        "fees ($%.2f net, $%.2f of it fees), $%.4f a trade "
        "with the best trade removed. Train agreed: %d "
        "trades, $%.4f a trade. All ten coins pooled, held "
        "out: %d trades, $%.4f a trade, $%.2f net. The bar "
        "declared before the run -- expectancy above zero, "
        "at least 30 trades, still above zero without the "
        "best trade -- failed on every count but the trade "
        "count, for this coin and for all ten."
        % (TEST_A_MEASURED, t["trades"], t["expectancy"],
           t["net"], t["fees"], t["ex_best"], tr["trades"],
           tr["expectancy"], POOLED_TEST["trades"],
           POOLED_TEST["expectancy"], POOLED_TEST["net"]))


def ensure_family_evidence(farm, now=None):
    """Register the ten coin TREND_PULLBACK variants and
    record the Test A proof for each, once.  Idempotent the
    way shadow.ensure_variants is: an existing registry row
    is left exactly as it stands, and a variant that already
    carries a record under the Test A snapshot is not
    recorded twice.  Called by the history/records pass; the
    campaign path itself only reads."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    fee_version = _fee_version()
    registered, recorded = [], []
    for product in PRODUCTS:
        variant = variant_for(product)
        if not farm.one("SELECT variant_id FROM "
                        "strategy_registry WHERE variant_id=?",
                        (variant,)):
            register_variant(
                farm, variant, LANE, _code_hash(),
                {"engine": "spot.py classify / make_campaign "
                           "/ advance, unmodified",
                 "strategy": STRATEGY,
                 "campaign_money": 100.0,
                 "split": "chronological 70/30, held-out "
                          "slice judged once",
                 "fees": "the program's own Coinbase preset "
                         "(spot.execution_fees)"},
                "BTC ETH SOL XRP DOGE ADA AVAX LINK LTC BCH "
                "hourly spot (Binance history)", TIMEFRAME,
                "closed-bar signal; the program's own "
                "campaign advance over the hourly bars that "
                "follow", fee_version, TEST_A_SNAPSHOT,
                now=now, status="shadow")
            registered.append(variant)
        if farm.one("SELECT id FROM strategy_proof_records "
                    "WHERE variant_id=? AND data_snapshot_id=?",
                    (variant, TEST_A_SNAPSHOT)):
            continue
        coin = product.replace("-USD", "")
        t = TEST_A[coin]["test"]
        record_proof(
            farm, variant, t["trades"], t["expectancy"], None,
            round(t["net"] / TEST_WINDOW_DAYS, 4),
            max_drawdown_dollars=None,
            worst_loss_dollars=round(-t["worst"], 4),
            beats_cash=False, beats_market_baseline=False,
            data_snapshot_id=TEST_A_SNAPSHOT,
            fee_schedule_version=fee_version,
            notes=_notes(product), now=now)
        recorded.append(variant)
    return {"registered": registered, "recorded": recorded,
            "variants": len(PRODUCTS)}


def _newest_record(farm, variant):
    try:
        return farm.one(
            "SELECT * FROM strategy_proof_records WHERE "
            "variant_id=? ORDER BY recorded_ts DESC, id DESC "
            "LIMIT 1", (variant,))
    except Exception:
        return None


def family_verdict(farm, product, strategy=STRATEGY):
    """The family evidence's word on one coin's campaign
    variant, read-only.  Returns None when the newest proof
    record for the variant is not this family's series (the
    family has no opinion; the rest of the book judges it),
    and a dict otherwise:

    * stood_down True -- the newest family record is proven
      negative by the house standard (expectancy at or
      below zero over at least PROVEN_NEGATIVE_MIN_TRADES
      out-of-sample trades).  ``plain`` names the measured
      expectancy and the trade count; it is the refusal of
      record.
    * stood_down False with turned True -- a newer family
      record turned positive: the stand-down the negative
      record earned is lifted by the evidence itself.
    * stood_down False with thin True -- the newest family
      record is negative but under the trade-count standard;
      it does not stand the family down (the capital
      verdict's own thin-negative sizing still applies).
    """
    if str(strategy or "").upper() != STRATEGY:
        return None
    variant = variant_for(product)
    rec = _newest_record(farm, variant)
    if not rec:
        return None
    snap = str(rec.get("data_snapshot_id") or "")
    if not snap.startswith(SERIES):
        return None
    n = int(rec.get("oos_trades") or 0)
    exp = rec.get("expectancy_after_costs")
    exp = None if exp is None else float(exp)
    base = {"variant_id": variant, "product": product,
            "snapshot": snap, "oos_trades": n,
            "expectancy_after_costs": exp,
            "recorded_ts": rec.get("recorded_ts")}
    if exp is not None and exp > 0:
        return dict(base, stood_down=False, turned=True,
                    plain=("The newest family evidence for %s "
                           "turned positive ($%.4f a trade over "
                           "%d out-of-sample trades), so the "
                           "campaign family's stand-down is "
                           "lifted by the evidence itself."
                           % (product, exp, n)))
    if exp is not None and exp <= 0 \
            and n >= PROVEN_NEGATIVE_MIN_TRADES:
        if exp < 0:
            measured = ("lost $%.2f a trade over %d "
                        "out-of-sample trades"
                        % (abs(exp), n))
        else:
            measured = ("made $0.00 a trade over %d "
                        "out-of-sample trades" % n)
        pooled = ""
        if snap == TEST_A_SNAPSHOT:
            pooled = (" All ten coins pooled: %d trades, "
                      "$%.2f lost a trade, $%.2f lost in all, "
                      "against $%.2f of fees on about $52 "
                      "gross."
                      % (POOLED_TEST["trades"],
                         abs(POOLED_TEST["expectancy"]),
                         abs(POOLED_TEST["net"]),
                         POOLED_TEST["fees"]))
        return dict(base, stood_down=True, turned=False,
                    plain=("TREND_PULLBACK coin campaigns "
                           "stand down on their measured "
                           "record: the engine test for %s %s "
                           "after the program's own fees.%s No "
                           "new campaign opens on this family "
                           "until new evidence in the same "
                           "record says otherwise."
                           % (product, measured, pooled)))
    return dict(base, stood_down=False, turned=False,
                thin=True,
                plain=("The newest family evidence for %s is "
                       "negative but thin (%s trades), so it "
                       "does not stand the family down."
                       % (product, n)))


def family_status(farm):
    """The stand-down as the Learning screen states it, read
    off the same records family_verdict reads.  ``plain`` is
    None when no coin stands down, so the screen shows
    nothing it cannot back."""
    down, turned = [], []
    for product in PRODUCTS:
        v = family_verdict(farm, product)
        if not v:
            continue
        if v.get("stood_down"):
            down.append(product)
        elif v.get("turned"):
            turned.append(product)
    if not down:
        return {"stood_down": [], "turned": turned,
                "plain": None}
    if len(down) == len(PRODUCTS):
        plain = ("Coin campaigns stand down: the trend-"
                 "pullback family lost $%.2f a trade over "
                 "%d out-of-sample trades after fees in its "
                 "engine test — every coin negative — so no "
                 "new campaign opens on it until new evidence "
                 "says otherwise."
                 % (abs(POOLED_TEST["expectancy"]),
                    POOLED_TEST["trades"]))
    else:
        plain = ("Coin campaigns stand down on %s: the "
                 "trend-pullback family's measured record "
                 "there is proven negative (%d out-of-sample "
                 "trades, $%.2f lost a trade after fees), so "
                 "no new campaign opens on those coins until "
                 "new evidence says otherwise."
                 % (", ".join(down), POOLED_TEST["trades"],
                    abs(POOLED_TEST["expectancy"])))
    return {"stood_down": down, "turned": turned,
            "plain": plain}
