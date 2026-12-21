"""Rebuilt pre-registered lanes, 2026-12-15 evidence. Paper only.

No strategy here is proven, and none is claimed to be. you,
2026-12-16: fake money exists to run real-life tests now, so a
signal that passes its real gates (fresh book/bars, edge after
fees, liquidity, timing, caps, its own loss plan) takes
evidence-sized PAPER money from the one main allowance, through
independent Risk (risk.py), as a dynamic_picks row in a
shadow-kalshi / shadow-coins book linked to its shadow_picks
signal. The signal row stays the tested record; the paper row is
the money, filled and exited on exactly the signal's next book /
next bar, never retroactively and never twice for one window or
coin already working. The shadow fill itself stays unconditional
so the evidence history never changes, but main paper rechecks
the actual fill before spending: a Kalshi ask that no longer
clears the lane's edge bar after the exact taker fee (or arrives
late, or has no real depth) is an honest no-fill with the money
released, never a chase. Entries hold and Emergency Stop block
new paper; planned exits still settle. Proof bars are never typed
here, and no real order path exists.

Kalshi: the report's one pre-registered candidate at its two
stated timings -- settlement-average variance sigma^2(T-40),
trailing-1-hour volatility (>=25 steps), no mean-error
calibration, no shrink, edge after the quadratic taker fee
> 3 cents, $10 maximum loss including fee, at most 150 whole
contracts, one decision a window a variant. The fill is the next
recorded real book for that window, unconditional (the report's
t+60s primary fill), capped by the quantity really at the best
ask; grading is the settled result, fee included. Walk-forward
looked good, the untouched holdout lost, ~250 cells were tested:
that is why this is a forward paper test, not income.

Coins: the two daily survivors exactly as tested in
strategy-rebuild/coins (signals on closed bars, taker next-bar
open, equal compounding sleeves on $1,000, Binance.US USDT prices
with Binance.US Tier I fees plus the tested per-coin taker
spread/slippage buffer). Source is stamped on every row and the
fee preset refuses any other venue's prices. The watcher records
Coinbase coins, which is a different source and is never mixed
in; daily Binance.US bars come from the saved cache and, only
when the shadow_binance_daily_fetch setting is on, one ledgered
request a coin a UTC day through the coin lane's paced getter
(at most one coin a cycle, no retry that day, 429 stops the host
in the getter and the VM harness). Expect dimes a day at best.
"""
import hashlib
import json
import math
import time
from pathlib import Path

from . import hive
from . import risk as capital
from .control import (ensure_schema as _control_schema, entries_held,
                      proof_verdict, record_proof, register_variant)
from .fees import KALSHI_FEE_VERSION, fee_fraction, get_preset
from .trading import book_asks, taker_fee

# Slice 3: every lane below runs through its hive lead and core
# crew (hive.py) -- loaded in the main thread, math in duplicate
# workers that touch no database, written by the main thread --
# and new shadow picks emit a capital intent for independent
# Risk and the shared risk allocator for the candidates in one cycle (risk.py). No rule here
# changed: same bands, edge, fills, fees and forward start, and
# shadow recording continues whatever capital answer comes back.
# Jobs are bounded to real work: no Kalshi job outside a decision
# band, no grading job with nothing to grade.

KALSHI_T12 = "kalshi-btc-15m-settle-vol1h-t12-edge3c-v1"
KALSHI_T10 = "kalshi-btc-15m-settle-vol1h-t10-edge3c-v1"
COIN_VOL = "coins-daily-vol-breakout-liquid10-binanceus-usdt-v1"
COIN_SMA = "coins-daily-sma100-core3-binanceus-usdt-v1"
COIN_SOURCE = "binanceus-usdt-daily"
LIQUID10 = "BTC ETH XRP SOL LTC DOGE ADA NEAR SUI LINK".split()
CORE3 = ["BTC", "ETH", "SOL"]
DAY = 86400
# Tested taker spread/slippage floors (coins/engine.py); the USDT
# snapshot half-spreads for these coins were all under the floors.
BUFFERS = {"BTC": .0003, "ETH": .0003}
CORE_BUFFER = set("SOL XRP DOGE ADA LINK LTC BCH AVAX".split())
KALSHI_BANDS = ((KALSHI_T12, 660.0, 720.0), (KALSHI_T10, 540.0, 600.0))
# The lane's one edge bar, decision and main-paper fill alike:
# model probability less ask less taker fee a contract must be
# STRICTLY over 3 cents ("edge_after_fee_gt" in the registered
# parameters). The shadow evidence fill stays unconditional; only
# the money rechecks it.
KALSHI_EDGE_BAR = 0.03     # PRIOR: the edge analyst (edge.py) owns
# the registered lane's bar now and moves it from the lane's graded
# outcomes; this constant is the starting value and the fallback.


def _registered_bar(farm):
    from . import edge as _edge
    value = _edge.value_for(farm, "kalshi", "registered", "edge_bar")
    return KALSHI_EDGE_BAR if value is None else float(value)
# A minute poll's next book, with the lane's own 180-second
# freshness limit (kalshi_decision, the intent's max data age) as
# the bound -- the same next-poll window trading.py's live-recorded
# fills use. A book later than that is not the tested t+60s fill
# and the decision model is stale against it, so main paper does
# not spend; the shadow row still records it.
KALSHI_FILL_MAX_LATENCY_SECONDS = 180.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_decisions(
 variant_id TEXT, symbol TEXT, decision_key TEXT, ts REAL,
 verdict TEXT, numbers TEXT,
 PRIMARY KEY(variant_id, symbol, decision_key));
CREATE TABLE IF NOT EXISTS shadow_picks(
 id INTEGER PRIMARY KEY, variant_id TEXT, lane TEXT, symbol TEXT,
 side TEXT, signal_ts REAL, decision_ts REAL, state TEXT,
 source TEXT, fee_schedule_version TEXT, decision_price REAL,
 model_prob REAL, edge REAL, fill_ts REAL, fill_price REAL,
 quantity REAL, dollars REAL, fee REAL, exit_ts REAL,
 exit_price REAL, pnl REAL, numbers TEXT, reason TEXT,
 created REAL, updated REAL,
 UNIQUE(variant_id, symbol, signal_ts));
CREATE TABLE IF NOT EXISTS shadow_daily_candles(
 source TEXT, symbol TEXT, ts REAL, open REAL, high REAL,
 low REAL, close REAL, volume REAL,
 PRIMARY KEY(source, symbol, ts));
CREATE TABLE IF NOT EXISTS shadow_lane_state(
 variant_id TEXT, symbol TEXT, start_bar_ts REAL,
 last_checked REAL, detail TEXT,
 PRIMARY KEY(variant_id, symbol));
CREATE TABLE IF NOT EXISTS shadow_fetch_ledger(
 source TEXT, symbol TEXT, day_ts REAL, attempt_ts REAL,
 state TEXT, detail TEXT,
 PRIMARY KEY(source, symbol, day_ts));
"""


def ensure_schema(farm):
    _control_schema(farm)
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'shadow_%'").fetchone()[0]
        if have >= 5:
            return
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def _code_hash():
    h = hashlib.sha256()
    for name in ("shadow.py", "fees.py"):
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()


def _variants():
    preset = get_preset("binanceus-advanced-tier1", COIN_SOURCE)
    kalshi = lambda t: {
        "model": "normal, no drift, settlement-average "
                 "sigma^2(T-40), trailing 1h vol, >=25 steps",
        "calibration": "none (no mean-error, no shrink)",
        "timing_seconds_left": t, "band": "first recorded poll in "
        "(%d,%d] seconds left" % (t - 60, t),
        "edge_after_fee_gt": KALSHI_EDGE_BAR, "max_loss_dollars": 10.0,
        "max_contracts": 150, "whole_contracts": True,
        "fill": "next recorded real book, unconditional, best-ask "
                "quantity cap", "one_decision_per_window": True}
    coins = {"source": COIN_SOURCE, "capital": 1000.0,
             "sizing": "equal compounding sleeves, full sleeve",
             "execution": "closed-bar signal, taker next-bar open",
             "taker_buffer": "BTC/ETH 0.03%, core alts 0.08%, "
                             "others 0.15% a side, on top of fee"}
    return [
        (KALSHI_T12, "kalshi", kalshi(720), "BTC 15m", "15m",
         "minute poll; decision book, next-book fill",
         KALSHI_FEE_VERSION,
         "kalshi-saved-db-2026-12-15T203355ET-669-windows"),
        (KALSHI_T10, "kalshi", kalshi(600), "BTC 15m", "15m",
         "minute poll; decision book, next-book fill",
         KALSHI_FEE_VERSION,
         "kalshi-saved-db-2026-12-15T203355ET-669-windows"),
        (COIN_VOL, "coins",
         dict(coins, rule="close > SMA50 and close-prev close > "
              "1.5xATR14(prev), contiguous 50; exit close < SMA10 "
              "next open or 30-bar max hold at open; gap exits "
              "prior close", coins=LIQUID10),
         " ".join(LIQUID10), "1d", "daily closed bars",
         preset["version"],
         "coins-2026-12-15-binanceus-usdt-daily"),
        (COIN_SMA, "coins",
         dict(coins, rule="close > SMA100, contiguous 100; exit "
              "close < SMA100 next open; gap exits prior close",
              coins=CORE3),
         " ".join(CORE3), "1d", "daily closed bars",
         preset["version"],
         "coins-2026-12-15-binanceus-usdt-daily"),
    ]


def _proofs():
    """The reports' real numbers, nothing smoothed. Expectancy is
    the reported PnL over the reported trades; a lower bound,
    worst loss or dollar drawdown the report did not state stays
    None, so it cannot qualify on an invented number."""
    preset = get_preset("binanceus-advanced-tier1", COIN_SOURCE)
    k = {"fee_schedule_version": KALSHI_FEE_VERSION,
         "data_snapshot_id":
         "kalshi-saved-db-2026-12-15T203355ET-669-windows"}
    c = {"fee_schedule_version": preset["version"],
         "data_snapshot_id": "coins-2026-12-15-binanceus-usdt-daily"}
    return {
        KALSHI_T12: [dict(
            k, oos_trades=123, expectancy_after_costs=189.22 / 123,
            expectancy_lower_bound=None,
            expected_dollars_per_day=36.92,
            max_drawdown_dollars=51.28, worst_loss_dollars=None,
            beats_cash=True, beats_market_baseline=False,
            notes="Walk-forward T-12m, 5.13 test days, +$36.92/day "
                  "+/-$16.71 SE, t=2.21, picked from ~250 cells; "
                  "the untouched live holdout lost at T-10m "
                  "(-$8.58/day, n=14) and T-5m (-$65.22/day, "
                  "n=18). Beating the market is not established; "
                  "no lower bound reported. Shadow only.")],
        KALSHI_T10: [dict(
            k, oos_trades=121, expectancy_after_costs=170.07 / 121,
            expectancy_lower_bound=None,
            expected_dollars_per_day=33.18,
            max_drawdown_dollars=46.21, worst_loss_dollars=None,
            beats_cash=True, beats_market_baseline=False,
            notes="Walk-forward T-10m, 5.13 test days, +$33.18/day "
                  "+/-$24.40 SE, t=1.36, ~250 cells tested. "
                  "Superseded by the untouched holdout below."),
            dict(
            k, oos_trades=14, expectancy_after_costs=-10.18 / 14,
            expectancy_lower_bound=None,
            expected_dollars_per_day=-8.58,
            max_drawdown_dollars=16.33, worst_loss_dollars=None,
            beats_cash=False, beats_market_baseline=False,
            notes="Untouched live holdout Dec 14-15, T-10m: "
                  "-$8.58/day, n=14 (T-5m -$65.22/day, n=18). "
                  "Small n, wrong sign. Newest record, so this "
                  "is the one the gate reads. Shadow only.")],
        COIN_VOL: [dict(
            c, oos_trades=95, expectancy_after_costs=89.64 / 95,
            expectancy_lower_bound=None,
            expected_dollars_per_day=0.126,
            max_drawdown_dollars=None, worst_loss_dollars=None,
            beats_cash=True, beats_market_baseline=True,
            notes="OOS 2025-01-01 to 2026-12-15, 714 days, $1,000 "
                  "Binance.US USDT matched: +8.96%, +$0.126/day, "
                  "95 trades, 44.2% win, max DD -20.1% (dollar DD "
                  "not reported), Sharpe 0.34. 129 variants "
                  "tested; Coinbase-matched OOS was -6.78%. No "
                  "lower bound reported. Shadow only.")],
        COIN_SMA: [dict(
            c, oos_trades=39, expectancy_after_costs=159.29 / 39,
            expectancy_lower_bound=None,
            expected_dollars_per_day=0.223,
            max_drawdown_dollars=None, worst_loss_dollars=None,
            beats_cash=True, beats_market_baseline=True,
            notes="OOS 2025-01-01 to 2026-12-15, 714 days, $1,000 "
                  "Binance.US USDT matched: +15.93%, +$0.223/day, "
                  "39 trades, 20.5% win, max DD -27.8% (dollar DD "
                  "not reported), Sharpe 0.40. Coinbase-matched "
                  "OOS was -14.83%. No lower bound reported. "
                  "Shadow only.")],
    }


def ensure_variants(farm, now=None):
    """Register the four variants and their proof records once.
    Bars are never typed; untyped bars mean nothing qualifies."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    made = []
    proofs = _proofs()
    for variant, lane, params, universe, tf, latency, fee, snap \
            in _variants():
        if not farm.one("SELECT variant_id FROM strategy_registry "
                        "WHERE variant_id=?", (variant,)):
            register_variant(farm, variant, lane, _code_hash(),
                             params, universe, tf, latency, fee,
                             snap, now=now, status="shadow")
            made.append(variant)
        if not farm.one("SELECT id FROM strategy_proof_records "
                        "WHERE variant_id=?", (variant,)):
            for i, proof in enumerate(proofs[variant]):
                record_proof(farm, variant, now=now + i, **proof)
    return made


def verdicts(farm):
    ensure_schema(farm)
    return {v: proof_verdict(farm, v)[1]
            for v in (KALSHI_T12, KALSHI_T10, COIN_VOL, COIN_SMA)}


# -- Kalshi ---------------------------------------------------------------

def _field(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _kalshi_work(item):
    """The pre-registered judgement, pure: same bands, edge after
    the quadratic fee, no calibration, no shrink."""
    snap, window, book, view = (item["snapshot"], item["window"],
                                item["book"], item["view"])
    at, close, left = item["at"], item["close"], item["seconds_left"]
    # The bar in force for this decision, supplied by the caller
    # from the edge analyst's learned value; the constant is the
    # prior for items built without one.
    bar = item.get("edge_bar")
    bar = KALSHI_EDGE_BAR if bar is None else float(bar)
    numbers = {"timing_seconds_left": item["timing"],
               "seconds_left": left, "edge_bar": bar,
               "spot": snap.get("standin"), "target": window.get("target"),
               "vol_1h": view.get("vol"), "vol_steps": view.get("returns"),
               "settlement_variance": "sigma^2(T-40)",
               "calibration": "none", "book_id": book.get("id"),
               "book_receipt_ts": book.get("receipt_ts"),
               "spot_ts": at, "close_ts": close,
               "model_why": view.get("why") or ""}
    best = None
    prob = view.get("prob")
    if prob is not None:
        for side, chance in (("yes", prob), ("no", 1 - prob)):
            asks = book_asks(book, side)
            if asks and 0 < asks[0][0] < 1:
                ask = asks[0][0]
                edge = chance - ask - 0.07 * ask * (1 - ask)
                numbers[side] = {"ask": ask, "ask_qty": asks[0][1],
                                 "chance": chance, "edge": edge}
                if best is None or edge > best[2]:
                    best = (side, chance, edge, ask)
    verdict = ("shadow_pick" if best and best[2] > bar
               else "no_model" if prob is None else "no_edge")
    # No intent and no size here: this worker is pure and touches
    # no database, and the size now comes from the sizing worker
    # (sizing.py), which reads the family's own settled record.
    # The main thread sizes the decision and builds the intent
    # in kalshi_decision's record step (_kalshi_intent).  The
    # flat half Kelly on the allowance that used to stand here
    # is gone: a family whose measured record earns no size
    # gets no paper pick, with the worker's numbers recorded on
    # the decision.
    return {"variant_id": item["variant_id"], "symbol": item["symbol"],
            "verdict": verdict, "numbers": numbers,
            "best": list(best) if best else None, "at": at,
            "close": close, "intent": None}


def _kalshi_intent(item, numbers, side, chance, edge, ask,
                   contracts, sized):
    """The paper-capital intent for one shadow-Kalshi decision,
    built in the main thread at the size the sizing worker gave
    (sizing.py): contracts is the worker's quantity, cut only
    by the real book's depth.  The intent carries the sizing
    dict so Risk allocates by it and the pick's numbers can
    show it."""
    fee = taker_fee(contracts, ask)
    return capital.make_intent(
        intent_key="shadow:%s:%s:%s" % (item["variant_id"],
                                         item["symbol"],
                                         item["close"]),
        variant_id=item["variant_id"], lane="kalshi",
        symbol=item["symbol"], side=side, price=ask,
        fee_schedule_version=KALSHI_FEE_VERSION,
        capacity_dollars=round(contracts * ask + fee, 6),
        # The model's own edge, named unproven; its standard
        # error is not known, so uncertainty stays None.
        expectancy_dollars=round(contracts * (chance - ask)
                                 - fee, 6),
        expectancy_source="shadow model edge, unproven",
        uncertainty_dollars=None,
        holding_days=max(item["seconds_left"], 0.0) / DAY,
        data_ts=item["at"],
        max_data_age_seconds=180,
        correlation_group="kalshi-btc-%s" % side,
        signal_ts=item["close"], shadow_state="pending_fill",
        max_loss_dollars=round(contracts * ask + fee, 6),
        loss_policy="full_stake", quantity=contracts,
        edge=edge, base_edge_bar=(KALSHI_EDGE_BAR
                                  if item.get("edge_bar") is None
                                  else float(item["edge_bar"])),
        seconds_left=item["seconds_left"],
        vol_1h=numbers.get("vol_1h"),
        spread=(round(numbers["yes"]["ask"]
                      + numbers["no"]["ask"] - 1.0, 6)
                if "yes" in numbers and "no" in numbers
                else None),
        model_prob=chance, claimed_fee_dollars=fee,
        fee_kind="taker", source="kalshi-recorded-book",
        sizing=sized,
        invalidation="the window settles; the decision edge "
        "was the whole claim, there is no stop",
        exit_plan="settlement at full stake, fee included")


def kalshi_decision(farm, result, now):
    """One pre-registered decision from this cycle's own recorded
    snapshot and real book. No request of any kind is made here.
    The main thread loads and writes; the shadow-kalshi lead's
    crew checks and judges it."""
    snap = _field(result, "snapshot") if result else None
    window = _field(result, "market") if result else None
    book = _field(result, "orderbook") if result else None
    if not snap or not window or not book:
        return None
    if book.get("ticker") and book["ticker"] != window.get("ticker"):
        return None
    close, opened = window.get("close_ts"), window.get("open_ts")
    if not close or not opened or not 840 <= close - opened <= 960:
        return None
    at = snap.get("ts")
    if at is None or abs(now - at) > 180:
        return None           # stale data decides nothing
    left = close - at
    band = next(((v, hi) for v, lo, hi in KALSHI_BANDS
                 if lo < left <= hi), None)
    if not band:
        return None           # no job outside a decision band
    variant, timing = band
    ticker = window["ticker"]
    if farm.one("SELECT variant_id FROM shadow_decisions WHERE "
                "variant_id=? AND symbol=? AND decision_key=?",
                (variant, ticker, str(close))):
        return None           # one decision a window, ever
    view = farm.trading.model_view(snap, window,
                                   vol_lookback_seconds=3600,
                                   minimum_returns=25)
    item = {"key": ticker, "variant_id": variant, "symbol": ticker,
            "edge_bar": _registered_bar(farm),
            "snapshot": dict(snap), "window": dict(window),
            "book": dict(book), "view": dict(view), "at": at,
            "close": close, "seconds_left": left, "timing": timing,
            "now": now, "capital_dollars": 0.0,
            "allowance": farm.trading.picks.effective_limits()
            .get("allowance"),
            "per_trade": farm.trading.picks.effective_limits()
            .get("per_trade")}

    def record(results):
        r = results[0].value
        numbers, verdict = r["numbers"], r["verdict"]
        intent = None
        if verdict == "shadow_pick":
            # Sizing, in the main thread (the worker that judged
            # the decision is pure and touches no database): the
            # sizing worker (sizing.py) sizes this family -- the
            # variant's own settled shadow-kalshi record --
            # against the Kalshi platform's own cash.  Not sized
            # means no paper pick: the shadow row below still
            # records the signal, and the worker's reason is
            # written on the decision's numbers, the way this
            # path records every refusal.
            side, chance, edge, ask = r["best"]
            from . import money as _money
            from . import sizing as _sizing
            platform_cash = _money.cash_available(farm.db, "kalshi")
            if platform_cash is None:
                sized = {"sized": False,
                         "reason": "the Kalshi platform account "
                         "is not started, so no paper size"}
            else:
                sized = _sizing.size_for(
                    farm, lane="shadow-kalshi", family=variant,
                    prob=chance, price=ask,
                    fee_per_unit=_money.kalshi_taker_fee(1, ask),
                    platform_cash=platform_cash, min_qty=1, now=now)
            numbers["sizing"] = sized
            if not sized.get("sized"):
                numbers["sizing_refusal"] = (
                    sized.get("reason")
                    or "the sizing worker stood this family down "
                    "on its measured record")
            else:
                contracts = int(min(
                    numbers[side]["ask_qty"],
                    int(sized.get("qty") or 0)))
                if contracts < 1:
                    numbers["sizing_refusal"] = (
                        "the real book's depth holds no whole "
                        "contract at the sized price")
                else:
                    intent = _kalshi_intent(
                        item, numbers, side, chance, edge, ask,
                        contracts, sized)
        farm.ex("INSERT OR IGNORE INTO shadow_decisions "
                "VALUES(?,?,?,?,?,?)",
                (variant, ticker, str(close), at, verdict,
                 json.dumps(numbers, default=str)))
        out = {"variant_id": variant, "symbol": ticker,
               "verdict": verdict, "intent": None}
        if verdict != "shadow_pick":
            return {"decision": out, "rows": 1}
        side, chance, edge, ask = r["best"]
        farm.ex(
            "INSERT OR IGNORE INTO shadow_picks(variant_id,lane,symbol,"
            "side,signal_ts,decision_ts,state,source,"
            "fee_schedule_version,decision_price,model_prob,edge,"
            "dollars,numbers,reason,created,updated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (variant, "kalshi", ticker, side, close, at,
             "pending_fill", "kalshi-recorded-book",
             KALSHI_FEE_VERSION, ask, chance, edge, 10.0,
             json.dumps(numbers, default=str),
             "Pre-registered lane: 1h-vol settlement model %.1f%% against "
             "the real %.1f-cent ask, %.1f cents over the fee; $10 "
             "maximum loss, fill is the next recorded book, "
             "unconditional. Evidence-sized paper if Risk allows."
             % (chance * 100, ask * 100, edge * 100), now, now))
        out.update(side=side, edge=edge, intent=intent)
        return {"decision": out, "rows": 2}

    job = hive.run_job(
        farm, "shadow-kalshi", "kalshi-decision", [item],
        _kalshi_work, now=now,
        data_check=lambda i: hive.Verdict(
            abs(i["now"] - i["at"]) <= 180
            and 840 <= i["close"] - i["window"]["open_ts"] <= 960
            and (not i["book"].get("ticker")
                 or i["book"]["ticker"] == i["symbol"]),
            "Fresh snapshot, 15m window, the book is this window's.",
            {"seconds_left": i["seconds_left"],
             "data_age_seconds": i["now"] - i["at"]}),
        safety=lambda i: hive.Verdict(
            i["capital_dollars"] == 0.0
            and any(v == i["variant_id"] and lo < i["seconds_left"]
                    <= hi for v, lo, hi in KALSHI_BANDS),
            "Pre-registered band, shadow only, $0 capital in the "
            "lane itself."),
        record=record)
    if job["state"] != "done":
        return {"variant_id": variant, "symbol": ticker,
                "verdict": "refused", "hive": hive.job_summary(job)}
    return dict(job["record"]["decision"],
                hive=hive.job_summary(job))

def _fill_work(item):
    """Next-book fill for one pending shadow pick, pure. A window
    with no later book is a no-fill, never a same-book fill."""
    r, book, now = item["row"], item["book"], item["now"]
    if not book:
        if now > r["signal_ts"] + 300:
            return {"id": r["id"], "action": "no_book"}
        return {"id": r["id"], "action": None}
    parsed = {"yes": json.loads(book["yes_bids_json"] or "[]"),
              "no": json.loads(book["no_bids_json"] or "[]")}
    asks = book_asks(parsed, r["side"])
    if not asks or not 0 < asks[0][0] < 1:
        return {"id": r["id"], "action": "no_fill",
                "fill_ts": book["receipt_ts"], "fill_price": None}
    ask, qty = asks[0][0], asks[0][1]
    contracts = int(min(150.0, qty,
                        10.0 / (ask + 0.07 * ask * (1 - ask))))
    while contracts and contracts * ask \
            + taker_fee(contracts, ask) > 10.0 + 1e-9:
        contracts -= 1
    if contracts < 1:
        return {"id": r["id"], "action": "no_fill",
                "fill_ts": book["receipt_ts"], "fill_price": ask}
    fee = taker_fee(contracts, ask)
    prob = r.get("model_prob")
    try:
        fill_bar = float(json.loads(r.get("numbers") or "{}")
                         .get("edge_bar") or KALSHI_EDGE_BAR)
    except (TypeError, ValueError):
        fill_bar = KALSHI_EDGE_BAR
    if (prob is None or not r.get("decision_ts")
            or not r["decision_ts"] < book["receipt_ts"]
            <= r["decision_ts"] + KALSHI_FILL_MAX_LATENCY_SECONDS
            or book["receipt_ts"] >= r["signal_ts"]
            or float(prob) - ask - fee / contracts
            <= fill_bar):
        return {"id": r["id"], "action": "no_fill",
                "fill_ts": book["receipt_ts"], "fill_price": ask}
    numbers = json.loads(r["numbers"] or "{}")
    numbers.update(fill_book_id=book["id"], fill_ask_qty=qty,
                   fill_bids=parsed[r["side"]],
                   latency_seconds=book["receipt_ts"]
                   - r["decision_ts"])
    return {"id": r["id"], "action": "open",
            "fill_ts": book["receipt_ts"], "fill_price": ask,
            "quantity": float(contracts),
            "dollars": round(contracts * ask
                             + taker_fee(contracts, ask), 6),
            "fee": taker_fee(contracts, ask), "numbers": numbers}


def _settled_work(item):
    r, w = item["row"], item["window"]
    if not w or w.get("result") not in ("yes", "no"):
        return {"id": r["id"], "action": None}
    won = w["result"] == r["side"]
    return {"id": r["id"], "action": "closed",
            "exit_ts": w.get("settlement_ts") or w.get("close_ts"),
            "exit_price": 1.0 if won else 0.0,
            "pnl": round((r["quantity"] if won else 0.0)
                         - r["quantity"] * r["fill_price"]
                         - r["fee"], 6)}


def _grading_job(farm, job, items, work, apply, now):
    if not items:
        return 0
    out = hive.run_job(
        farm, "grading", job, items, work, now=now,
        data_check=lambda i: hive.Verdict(
            i["row"].get("lane") == "kalshi" and bool(i["row"].get("id")),
            "A saved Kalshi shadow pick, loaded with its book or "
            "window in the main thread."),
        safety=lambda i: hive.Verdict(
            i["row"].get("state") in ("pending_fill", "open"),
            "Grading a shadow row only; no money table, and a "
            "closed row is never regraded."),
        record=lambda results: {"changed": sum(
            apply(r.value) for r in results)})
    if out["state"] != "done":
        raise RuntimeError("Grading job %s: %s"
                           % (out["state"], out["reason"]))
    return out["record"]["changed"]


def grade_kalshi_shadow(farm, now):
    """Next-book fills, then settled grading, exactly -- through
    the grading lead, one duplicate worker per pick, the main
    thread loading and writing. No job when nothing is due."""
    items = []
    for r in farm.q("SELECT * FROM shadow_picks WHERE lane='kalshi' "
                    "AND state='pending_fill' ORDER BY id"):
        numbers = json.loads(r["numbers"] or "{}")
        book = farm.one(
            "SELECT * FROM kalshi_orderbooks WHERE ticker=? AND "
            "id>? ORDER BY id LIMIT 1",
            (r["symbol"], numbers.get("book_id") or 0)) \
            if numbers.get("book_id") else farm.one(
            "SELECT * FROM kalshi_orderbooks WHERE ticker=? AND "
            "receipt_ts>? ORDER BY receipt_ts, id LIMIT 1",
            (r["symbol"], numbers.get("book_receipt_ts")
             or r["decision_ts"]))
        items.append({"key": str(r["id"]), "row": r, "book": book,
                      "now": now})

    def apply_fill(t):
        if not t["action"]:
            return 0
        if t["action"] == "no_book":
            farm.ex("UPDATE shadow_picks SET state='no_fill',pnl=0,"
                    "updated=?,reason=reason||? WHERE id=?",
                    (now, " No later book was recorded, so no "
                     "shadow fill was invented.", t["id"]))
        elif t["action"] == "no_fill" and t["fill_price"] is None:
            farm.ex("UPDATE shadow_picks SET state='no_fill',pnl=0,"
                    "fill_ts=?,updated=? WHERE id=?",
                    (t["fill_ts"], now, t["id"]))
        elif t["action"] == "no_fill":
            farm.ex("UPDATE shadow_picks SET state='no_fill',pnl=0,"
                    "fill_ts=?,fill_price=?,updated=? WHERE id=?",
                    (t["fill_ts"], t["fill_price"], now, t["id"]))
        else:
            farm.ex("UPDATE shadow_picks SET state='open',fill_ts=?,"
                    "fill_price=?,quantity=?,dollars=?,fee=?,"
                    "numbers=?,updated=? WHERE id=?",
                    (t["fill_ts"], t["fill_price"], t["quantity"],
                     t["dollars"], t["fee"],
                     json.dumps(t["numbers"], default=str), now,
                     t["id"]))
        return 1
    changed = _grading_job(farm, "kalshi-shadow-fills", items,
                           _fill_work, apply_fill, now)
    items = [{"key": str(r["id"]), "row": r, "now": now,
              "window": farm.one(
                  "SELECT * FROM kalshi_windows WHERE ticker=?",
                  (r["symbol"],))}
             for r in farm.q("SELECT * FROM shadow_picks WHERE "
                             "lane='kalshi' AND state='open' "
                             "ORDER BY id")]

    def apply_settled(t):
        if not t["action"]:
            return 0
        farm.ex("UPDATE shadow_picks SET state='closed',exit_ts=?,"
                "exit_price=?,pnl=?,updated=? WHERE id=?",
                (t["exit_ts"], t["exit_price"], t["pnl"], now,
                 t["id"]))
        return 1
    settled = _grading_job(farm, "kalshi-shadow-settled",
                           items, _settled_work,
                           apply_settled, now)
    if settled:
        # Closed shadow outcomes are the learning ledger's raw
        # material: the grading landing IS the evidence event
        # (events.py), fired now so the history crew's learning
        # pass runs on it instead of finding the rows whenever
        # the backstop cadence happens to land.
        try:
            from . import events
            events.emit_evidence(
                farm, events.GRADING,
                "%d Kalshi shadow outcome%s just closed and "
                "graded. New graded evidence for the learning "
                "crew and the analysts."
                % (settled, "" if settled == 1 else "s"),
                platform="kalshi",
                payload={"shadow_closed": settled}, now=now)
        except Exception:
            pass
    return changed + settled

# -- daily coins, exactly as tested ----------------------------------------

def _sma(bars, n):
    out, total = [None] * len(bars), 0.0
    for i, b in enumerate(bars):
        total += b["close"]
        if i >= n:
            total -= bars[i - n]["close"]
        if i >= n - 1:
            out[i] = total / n
    return out


def _atr(bars, n=14):
    out, ranges = [None] * len(bars), []
    for i, b in enumerate(bars):
        ranges.append(b["high"] - b["low"] if i == 0 else max(
            b["high"] - b["low"], abs(b["high"] - bars[i - 1]["close"]),
            abs(b["low"] - bars[i - 1]["close"])))
        if i >= n - 1:
            out[i] = sum(ranges[i - n + 1:i + 1]) / n
    return out


def _contiguous(bars, i, n):
    return i - n >= 0 and bars[i]["ts"] - bars[i - n]["ts"] <= n * DAY * 1.5


def coin_trades(variant, bars, start_bar_ts):
    """coins/engine.py signal_trades for the two survivors, with
    the live tail kept pending/open instead of forced shut at the
    last close. Bars are closed daily dicts, oldest first."""
    bars = sorted(bars, key=lambda b: b["ts"])
    if variant == COIN_VOL:
        a, trend, exit_ma = _atr(bars), _sma(bars, 50), _sma(bars, 10)
        entry = lambda i: (i > 0 and a[i - 1] is not None
                           and trend[i] is not None
                           and bars[i]["close"] > trend[i]
                           and bars[i]["close"] - bars[i - 1]["close"]
                           > 1.5 * a[i - 1] and _contiguous(bars, i, 50))
        leaves = lambda j: (exit_ma[j] is not None
                            and bars[j]["close"] < exit_ma[j])
        max_hold = 30
    elif variant == COIN_SMA:
        trend = _sma(bars, 100)
        entry = lambda i: (trend[i] is not None
                           and _contiguous(bars, i, 100)
                           and bars[i]["close"] > trend[i])
        leaves = lambda j: (trend[j] is not None
                            and bars[j]["close"] < trend[j])
        max_hold = None
    else:
        raise ValueError("No daily coin rule %r." % variant)
    trades = []
    i = next((k for k, b in enumerate(bars) if b["ts"] >= start_bar_ts),
             len(bars))
    while i < len(bars):
        if not entry(i):
            i += 1
            continue
        trade = {"signal_ts": bars[i]["ts"],
                 "signal_close": bars[i]["close"], "state": "pending_fill"}
        if i + 1 >= len(bars):
            trades.append(trade)
            break
        if bars[i + 1]["ts"] - bars[i]["ts"] > DAY * 1.5:
            i += 1
            continue
        ei = i + 1
        trade.update(state="open", fill_ts=bars[ei]["ts"],
                     fill_price=bars[ei]["open"])
        xi = None
        j = ei
        while j < len(bars):
            if j > ei and bars[j]["ts"] - bars[j - 1]["ts"] > DAY * 1.5:
                xi = j - 1
                trade.update(exit_ts=bars[xi]["ts"],
                             exit_price=bars[xi]["close"],
                             exit_why="gap: out at prior close")
                break
            if max_hold and j - ei >= max_hold:
                xi = j
                trade.update(exit_ts=bars[j]["ts"],
                             exit_price=bars[j]["open"],
                             exit_why="30-bar max hold, at open")
                break
            if leaves(j):
                if j + 1 < len(bars) and \
                        bars[j + 1]["ts"] - bars[j]["ts"] <= DAY * 1.5:
                    xi = j + 1
                    trade.update(exit_ts=bars[xi]["ts"],
                                 exit_price=bars[xi]["open"],
                                 exit_why="exit signal, next open")
                    break
                if j + 1 >= len(bars):
                    trade["exit_signal_ts"] = bars[j]["ts"]
                    break
            j += 1
        if xi is not None:
            trade["state"] = "closed"
        trades.append(trade)
        if xi is None:
            break
        i = max(xi, i + 1)
    return trades


def _buffer(symbol):
    return BUFFERS.get(symbol, .0008 if symbol in CORE_BUFFER else .0015)


def _coin_work(item):
    """One coin's whole daily lane, pure: the tested rule, the
    compounding sleeve and the costs, exactly as before. A new
    pending or open pick also emits its capital intent; a pick
    first seen already closed was never a capital question."""
    variant, symbol, bars = (item["variant_id"], item["symbol"],
                             item["bars"])
    fee, sleeve = item["fee_fraction"], 1000.0 / item["coin_count"]
    cost = fee + _buffer(symbol)
    rows, intents = [], []
    for t in coin_trades(variant, bars, item["start_bar_ts"]):
        pnl = qty = fees = None
        if t.get("fill_price"):
            qty = sleeve / (t["fill_price"] * (1 + cost))
            fees = qty * t["fill_price"] * fee
        if t["state"] == "closed":
            ret = (t["exit_price"] * (1 - cost)
                   / (t["fill_price"] * (1 + cost)) - 1)
            pnl = round(sleeve * ret, 6)
            fees = round(fees + qty * t["exit_price"] * fee, 6)
        numbers = {"sleeve_dollars": round(sleeve, 6),
                   "taker_fee_fraction": fee,
                   "taker_buffer_fraction": _buffer(symbol),
                   "signal_close": t["signal_close"],
                   "exit_why": t.get("exit_why"),
                   "exit_signal_ts": t.get("exit_signal_ts"),
                   "bars_saved": len(bars)}
        rows.append({"trade": t, "quantity": qty,
                     "dollars": round(sleeve, 6), "fee": fees,
                     "pnl": pnl, "numbers": numbers})
        if t["signal_ts"] not in item["existing"] \
                and t["state"] in ("pending_fill", "open"):
            proof = item["proof"] or {}
            # Research sleeve stays research; paper capacity is this
            # coin's recent daily movement and proof expectancy.
            closes = [b["close"] for b in bars[-31:] if b.get("close")]
            moves = [abs(closes[i]/closes[i-1]-1) for i in range(1,len(closes))] or [0.02]
            vol = sum(moves)/len(moves)
            expectancy = max(0.0, float(proof.get("expectancy_after_costs") or 0.0))
            cap_dollars = round(float(item.get("allowance") or 0.0)
                * min(0.65, expectancy / max(1.0, expectancy + 2.0))
                / (1.0 + 12.0 * vol), 6)
            numbers.update(own_daily_volatility=round(vol,6), own_capacity_dollars=cap_dollars)
            intents.append(capital.make_intent(
                intent_key="shadow:%s:%s:%s" % (variant, symbol,
                                                 t["signal_ts"]),
                variant_id=variant, lane="coins", symbol=symbol,
                side="long", price=t["signal_close"],
                fee_schedule_version=item["fee_version"],
                fee_preset_id="binanceus-advanced-tier1",
                fee_kind="taker", source=COIN_SOURCE,
                buffer_fraction=_buffer(symbol),
                spread=_buffer(symbol),
                capacity_dollars=cap_dollars,
                # The variant's out-of-sample average, named as
                # such; the reports state no standard error, and
                # the SMA lane no holding time, so those stay None.
                expectancy_dollars=proof.get(
                    "expectancy_after_costs"),
                expectancy_source="variant out-of-sample average "
                "per trade, unproven",
                uncertainty_dollars=None,
                holding_days=30.0 if variant == COIN_VOL else None,
                data_ts=t["signal_ts"] + DAY,
                max_data_age_seconds=DAY, correlation_group="crypto-long",
                signal_ts=t["signal_ts"], shadow_state=t["state"],
                expected_dollars_per_day=proof.get(
                    "expected_dollars_per_day"),
                max_loss_dollars=cap_dollars,
                loss_policy="CUT_LOSSES",
                claimed_fee_dollars=round(cap_dollars * fee * 2, 6),
                invalidation="the tested exit signal on a closed "
                "daily bar",
                exit_plan="next-bar open after the exit signal"
                + (", 30-bar max hold" if variant == COIN_VOL
                   else "") + "; gap exits prior close"))
        if pnl is not None:
            sleeve += pnl
    return {"symbol": symbol, "rows": rows, "intents": intents,
            "bars": len(bars),
            "newest": bars[-1]["ts"] if bars else None}


def _coin_data_check(item):
    bars = item["bars"]
    times = [b["ts"] for b in bars]
    ok = (times == sorted(set(times))
          and all(t + DAY <= item["now"] for t in times)
          and all(b["close"] and b["close"] > 0 for b in bars))
    return hive.Verdict(
        ok, "%d closed %s bars in order, none forming, no bad "
        "close." % (len(bars), COIN_SOURCE) if ok else
        "Bars are out of order, unclosed or bad; this coin is "
        "stopped, the others run.",
        {"bars": len(bars), "newest": times[-1] if times else None,
         "start_bar_ts": item["start_bar_ts"]})


def coin_lane(farm, variant, coins, now):
    """The main thread loads states and bars and writes every
    row; duplicate workers do one coin's math each."""
    preset = get_preset("binanceus-advanced-tier1", COIN_SOURCE)
    fee = fee_fraction(preset, "taker")
    proof = farm.one("SELECT expectancy_after_costs, "
                     "expected_dollars_per_day FROM "
                     "strategy_proof_records WHERE variant_id=? "
                     "ORDER BY recorded_ts DESC, id DESC LIMIT 1",
                     (variant,))
    existing = {}
    for r in farm.q("SELECT symbol, signal_ts FROM shadow_picks "
                    "WHERE variant_id=?", (variant,)):
        existing.setdefault(r["symbol"], []).append(r["signal_ts"])
    items = []
    for symbol in coins:
        state = farm.one("SELECT * FROM shadow_lane_state WHERE "
                         "variant_id=? AND symbol=?", (variant, symbol))
        if not state:
            # Forward only: the first signal bar is the bar forming
            # now, so no close already known can become a pick.
            start = math.floor(now / DAY) * DAY
            farm.ex("INSERT OR IGNORE INTO shadow_lane_state "
                    "VALUES(?,?,?,?,?)",
                    (variant, symbol, start, now,
                     "starts flat; first signal bar is the bar "
                     "forming at registration"))
            state = {"start_bar_ts": start}
        items.append({
            "key": symbol, "variant_id": variant, "symbol": symbol,
            "coin_count": len(coins), "now": now,
            "start_bar_ts": state["start_bar_ts"],
            "fee_fraction": fee, "fee_version": preset["version"],
            "source": COIN_SOURCE, "capital_dollars": 0.0,
            "proof": proof, "existing": existing.get(symbol, []),
            "allowance": farm.trading.picks.effective_limits()
            .get("allowance"),
            "per_trade": farm.trading.picks.effective_limits()
            .get("per_trade"),
            "bars": farm.q("SELECT * FROM shadow_daily_candles "
                           "WHERE source=? AND symbol=? AND ts+?<=? "
                           "ORDER BY ts",
                           (COIN_SOURCE, symbol, DAY, now))})

    def record(results):
        out = {"variant_id": variant, "rows": 0, "coins": {},
               "intents": []}
        for result in results:
            r, symbol = result.value, result.value["symbol"]
            for row in r["rows"]:
                t = row["trade"]
                farm.ex(
                    "INSERT INTO shadow_picks(variant_id,lane,symbol,"
                    "side,signal_ts,decision_ts,state,source,"
                    "fee_schedule_version,decision_price,fill_ts,"
                    "fill_price,quantity,dollars,fee,exit_ts,"
                    "exit_price,pnl,numbers,reason,created,updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
                    "?,?) ON CONFLICT(variant_id,symbol,signal_ts) "
                    "DO UPDATE SET state=excluded.state,"
                    "fill_ts=excluded.fill_ts,"
                    "fill_price=excluded.fill_price,"
                    "quantity=excluded.quantity,"
                    "dollars=excluded.dollars,fee=excluded.fee,"
                    "exit_ts=excluded.exit_ts,"
                    "exit_price=excluded.exit_price,pnl=excluded.pnl,"
                    "numbers=excluded.numbers,"
                    "updated=excluded.updated",
                    (variant, "coins", symbol, "long", t["signal_ts"],
                     t["signal_ts"] + DAY, t["state"], COIN_SOURCE,
                     preset["version"], t["signal_close"],
                     t.get("fill_ts"), t.get("fill_price"),
                     row["quantity"], row["dollars"], row["fee"],
                     t.get("exit_ts"), t.get("exit_price"),
                     row["pnl"],
                     json.dumps(row["numbers"], default=str),
                     "Pre-registered lane, %s: daily rule exactly as tested, "
                     "Binance.US Tier I taker fee plus the tested "
                     "buffer. Evidence-sized paper if Risk allows." % COIN_SOURCE,
                     now, now))
                out["rows"] += 1
            farm.ex("UPDATE shadow_lane_state SET last_checked=?,"
                    "detail=? WHERE variant_id=? AND symbol=?",
                    (now, "%d closed %s bars, newest %s"
                     % (r["bars"], COIN_SOURCE,
                        r["newest"] if r["newest"] is not None
                        else "none"), variant, symbol))
            out["coins"][symbol] = {"bars": r["bars"],
                                    "newest": r["newest"]}
            out["intents"] += r["intents"]
        return out

    job = hive.run_job(
        farm, "shadow-coins", "daily-%s" % variant, items,
        _coin_work, now=now, data_check=_coin_data_check,
        safety=lambda i: hive.Verdict(
            i["variant_id"] in (COIN_VOL, COIN_SMA)
            and i["source"] == COIN_SOURCE
            and i["fee_version"] == preset["version"]
            and i["capital_dollars"] == 0.0,
            "Registered daily variant, its own venue's bars and "
            "fees, shadow only, $0 capital in the lane itself."),
        record=record,
        summarize=lambda i: {"symbol": i["symbol"],
                             "variant_id": i["variant_id"],
                             "bars": len(i["bars"]),
                             "start_bar_ts": i["start_bar_ts"],
                             "source": i["source"]})
    if job["state"] == "failed":
        raise RuntimeError("Coin lane %s: %s"
                           % (variant, job["reason"]))
    out = job["record"] or {"variant_id": variant, "rows": 0,
                            "coins": {}, "intents": []}
    return dict(out, hive=hive.job_summary(job))

def import_daily_cache(farm, directory, now=None):
    """Saved Binance.US USDT daily cache into the shadow table.
    Local files only, closed bars only, no provider request."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    total = {}
    for symbol in LIQUID10:
        path = Path(directory) / ("candles_bus_%sUSDT_1d.json" % symbol)
        if not path.exists():
            continue
        rows = [(COIN_SOURCE, symbol, float(r[0]), float(r[3]),
                 float(r[2]), float(r[1]), float(r[4]), float(r[5]))
                for r in json.loads(path.read_text(encoding="utf-8"))
                if len(r) >= 6 and float(r[0]) + DAY <= now
                and min(float(r[1]), float(r[2]), float(r[3]),
                        float(r[4])) > 0]
        with farm.lock:
            farm.db.executemany(
                "INSERT OR REPLACE INTO shadow_daily_candles "
                "VALUES(?,?,?,?,?,?,?,?)", rows)
            farm.db.commit()
        total[symbol] = len(rows)
    return total


def refresh_daily_one(farm, now, getter=None):
    """At most one coin, one ledgered request a coin a UTC day,
    no retry that day whatever happens. Normal automation (only
    an explicit 0 turns it off); the paced getter does pacing and
    stops a 429 host cold."""
    if farm.get_setting("shadow_binance_daily_fetch", "") == "0":
        return {"ran": False, "reason": "daily fetch was turned "
                "off; saved bars only, no request made"}
    if farm.trading.is_stopped():
        return {"ran": False, "reason": "Emergency Stop: no "
                "daily-bar request made"}
    try:
        paused = float(farm.get_setting("spot_paused_until", "") or 0)
    except (TypeError, ValueError):
        paused = 0.0
    if now < paused:
        return {"ran": False, "paused_until": paused,
                "reason": "coin provider pause is active; no "
                "daily-bar request and no ledger row burned"}
    day = math.floor(now / DAY) * DAY
    for symbol in LIQUID10:
        latest = farm.one("SELECT MAX(ts) ts FROM shadow_daily_candles "
                          "WHERE source=? AND symbol=?",
                          (COIN_SOURCE, symbol))
        if latest and latest["ts"] is not None \
                and latest["ts"] >= day - DAY:
            continue
        if farm.one("SELECT symbol FROM shadow_fetch_ledger WHERE "
                    "source=? AND symbol=? AND day_ts=?",
                    (COIN_SOURCE, symbol, day)):
            continue
        farm.ex("INSERT INTO shadow_fetch_ledger VALUES(?,?,?,?,?,?)",
                (COIN_SOURCE, symbol, day, now, "attempted",
                 "ledgered before the request; no retry today"))
        start = int((latest["ts"] + DAY) if latest and latest["ts"]
                    else day - 1000 * DAY)
        url = ("https://api.binance.us/api/v3/klines?symbol=%sUSDT"
               "&interval=1d&startTime=%d&endTime=%d&limit=1000"
               % (symbol, start * 1000, int(day) * 1000))
        try:
            rows = (getter or farm.spot.get)(url) or []
        except Exception as e:
            farm.ex("UPDATE shadow_fetch_ledger SET state='error',"
                    "detail=? WHERE source=? AND symbol=? AND day_ts=?",
                    ("%s: %s; no retry today" % (type(e).__name__, e),
                     COIN_SOURCE, symbol, day))
            return {"ran": True, "symbol": symbol, "requests": 1,
                    "error": str(e)}
        saved = [(COIN_SOURCE, symbol, float(r[0]) / 1000, float(r[1]),
                  float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                 for r in rows if len(r) >= 6
                 and float(r[0]) / 1000 + DAY <= now]
        with farm.lock:
            farm.db.executemany(
                "INSERT OR REPLACE INTO shadow_daily_candles "
                "VALUES(?,?,?,?,?,?,?,?)", saved)
            farm.db.commit()
        farm.ex("UPDATE shadow_fetch_ledger SET state='done',detail=? "
                "WHERE source=? AND symbol=? AND day_ts=?",
                ("%d closed bars" % len(saved), COIN_SOURCE, symbol, day))
        return {"ran": True, "symbol": symbol, "requests": 1,
                "bars": len(saved)}
    return {"ran": False, "reason": "every coin is current or "
            "already ledgered today; no request made"}


# -- paper money for the pre-registered lanes ------------------------------
# One allowance, separate books: dynamic_picks is the ONLY money
# table (picks.money_truth / summary read every lane), the lane
# label is the book, external_id links the signal row. A new lane
# (Polymarket next) follows this exact contract -- see
# agent-farm-vm-run/paper-money/CONTRACT.md.
PAPER_LANES = {"kalshi": "shadow-kalshi", "coins": "shadow-coins"}


def _paper_duplicate(farm, shadow):
    for r in farm.q("SELECT lane, symbol FROM dynamic_picks WHERE "
                    "state IN ('pending','open')"):
        if shadow["lane"] == "kalshi" \
                and r["symbol"] == shadow["symbol"]:
            return "this window already has paper money working"
        if shadow["lane"] == "coins" and r["lane"] in (
                "coins", "shadow-coins") and str(
                r["symbol"]).split("-")[0] == shadow["symbol"]:
            return "%s already has paper money working" % shadow["symbol"]
    return None


def _kalshi_crew(farm, shadow, intent, alloc, dollars, now):
    """The per-pick core crew, doing its jobs before any money is
    reserved. Paper money is the only fake part: each role
    rechecks the real saved book, model, fees, timing, Risk
    verdict and cash room, and any refusal creates no pick.
    Returns (passed checks, refusal or None); the checks written
    on the pick are these exact results, never labels added
    after the fact."""
    picks = farm.trading.picks
    try:
        saved = json.loads(shadow["numbers"] or "{}")
    except ValueError:
        saved = {}
    side = shadow["side"]
    book_side = saved.get(side) or {}
    ask = _finite(shadow["decision_price"])
    prob = _finite(shadow["model_prob"])
    decided = _finite(shadow["decision_ts"])
    close = _finite(shadow["signal_ts"])
    left = _finite(saved.get("seconds_left"))
    if left is None and decided is not None and close is not None:
        left = close - decided
    band = next((b for b in KALSHI_BANDS
                 if b[0] == shadow["variant_id"]), None)
    depth = _finite(book_side.get("ask_qty"))
    edge = (prob - ask - 0.07 * ask * (1 - ask)
            if prob is not None and ask is not None else None)
    qty = int(intent.get("quantity") or 0)
    fee = taker_fee(qty, ask) if qty and ask and 0 < ask < 1 else None
    room = (alloc.get("numbers") or {}).get("room") or {}
    risk_numbers = {}
    if alloc.get("intent_id"):
        try:
            row = farm.one("SELECT numbers FROM risk_decisions "
                           "WHERE intent_id=? ORDER BY ts DESC",
                           (alloc["intent_id"],))
            risk_numbers = json.loads(row["numbers"] or "{}") \
                if row else {}
        except Exception:
            risk_numbers = {}
    decision = farm.one(
        "SELECT verdict FROM shadow_decisions WHERE variant_id=? "
        "AND symbol=? AND ts=?", (shadow["variant_id"],
                                  shadow["symbol"], decided))
    limits = picks.effective_limits()
    age = None if decided is None else now - decided
    apart = (abs(saved["book_receipt_ts"] - saved["spot_ts"])
             if saved.get("book_receipt_ts") is not None
             and saved.get("spot_ts") is not None else None)
    checks = [
        ("Coordinator",
         not farm.trading.is_stopped() and not entries_held(farm)
         and picks.enabled(),
         "Pick opened under the one allowance; every role below "
         "must pass before money is reserved.",
         "New trades are stopped, held, or dynamic picks are off.",
         {"allowance": limits.get("allowance"),
          "bounds_mode": limits.get("bounds_mode")}),
        ("Eyes/Data",
         bool(saved.get("book_id")) and saved.get("spot") is not None
         and saved.get("target") is not None and ask is not None,
         "Real recorded book, Bitcoin price and target in hand.",
         "Incomplete recorded data; unknown means stop.",
         {"book_id": saved.get("book_id"), "spot": saved.get("spot"),
          "target": saved.get("target"), "ask": ask}),
        ("Data Check",
         age is not None and -60 <= age <= 180
         and (apart is None or apart <= 30),
         "Decision data fresh; spot and real book are one moment.",
         "Decision data too old, or spot and book too far apart.",
         {"age_seconds": age, "book_spot_apart_seconds": apart,
          "book_receipt_ts": saved.get("book_receipt_ts")}),
        ("Scanner",
         bool(decision and decision["verdict"] == "shadow_pick"),
         "The registered decision for this window found this pick.",
         "No saved decision for this window backs this pick.",
         {"variant_id": shadow["variant_id"],
          "decision_ts": decided}),
        ("Market State",
         close is not None and close > now and band is not None,
         "15-minute Bitcoin window still open.",
         "This window is closed or its length is unknown.",
         {"close_ts": close, "seconds_left": left}),
        ("Timeframe",
         band is not None and left is not None
         and band[1] < left <= band[2],
         "15m market; its record stays with that length.",
         "Outside this strategy's registered 15m timing band.",
         {"timeframe": "15m", "band_seconds": list(band[1:])
          if band else None, "seconds_left": left}),
        ("Analyst/Fair Value",
         prob is not None and 0 < prob < 1,
         "Settlement model chance %.1f%% from recorded data."
         % ((prob or 0) * 100),
         "No model chance; nothing guessed.",
         {"model_prob": prob, "price": ask,
          "vol_1h": saved.get("vol_1h"),
          "calibration": "none: registered raw model, named"}),
        ("Timing/Opportunity",
         left is not None and left > 0 and close is not None
         and close > now,
         "Judged with %.0f seconds left, inside its band."
         % (left or 0),
         "No time left to be in this market.",
         {"seconds_left": left, "close_ts": close}),
        ("Strategy",
         edge is not None and edge > _registered_bar(farm),
         "Edge after the taker fee %.2f cents clears the "
         "%.2f-cent bar." % ((edge or 0) * 100,
                             _registered_bar(farm) * 100),
         "Edge after the taker fee is not over the %.2f-cent bar."
         % (_registered_bar(farm) * 100),
         {"edge": edge, "saved_edge": shadow["edge"],
          "min_edge": _registered_bar(farm)}),
        ("Fees/Liquidity",
         bool(depth and depth > 0) and fee is not None
         and (intent.get("spread") is None
              or intent["spread"] <= 0.25)
         and bool(saved.get("no" if side == "yes" else "yes")),
         "Real depth %g contracts at the ask; exact taker fee "
         "$%.4f at capacity; buyers exist on the other side."
         % (depth or 0, fee or 0),
         "No real depth, no way out, or the spread is too wide.",
         {"ask_qty": depth, "spread": intent.get("spread"),
          "fee_at_capacity": fee, "contracts_at_capacity": qty}),
        ("Accuracy/History",
         alloc.get("risk_ok") is not False,
         "Evidence verdict read by Risk: %s; learning and proof "
         "size this pick, a benched or proven-negative band "
         "gets $0." % (risk_numbers.get("evidence_class")
                        or "unproven"),
         "Risk refused the evidence behind this pick.",
         {"evidence_class": risk_numbers.get("evidence_class"),
          "proof": risk_numbers.get("proof"),
          "learning": risk_numbers.get("learning")}),
        ("Portfolio",
         all(dollars <= float(room[k]) + 1e-6
             for k in ("cash", "shared_bet_context")
             if room.get(k) is not None),
         "Actual cash and money already on the shared bet "
         "allow $%.2f; this window has no other paper money."
         % dollars,
         "No actual cash for this size.",
         {"room": room, "dollars": dollars,
          "group": intent.get("correlation_group")}),
        ("Risk",
         alloc.get("risk_ok") is not False and dollars > 0
         and (room.get("own_capacity") is None
              or dollars <= float(room["own_capacity"]) + 1e-6),
         "Independent Risk passed it at full stake; this trade "
         "gets its own loss, pause and profit plan.",
         "Independent Risk refused this pick or its size.",
         {"risk_ok": alloc.get("risk_ok"),
          "risk_reasons": alloc.get("risk_reasons"),
          "max_loss_dollars": dollars, "caps": risk_numbers.get(
              "caps")}),
    ]
    passed = []
    for role, ok, yes, no, numbers in checks:
        if not ok:
            return passed, "%s refused: %s" % (role, no)
        passed.append((role, yes, numbers))
    return passed, None


def create_shadow_paper(farm, intents, capital_out, now):
    """Risk-allocated dollars become pending paper rows. $0, a
    duplicate window/coin, a signal first seen already filled
    (retroactive), the hold, Emergency Stop or dynamic picks off
    all create nothing, in plain words in the return value."""
    picks = farm.trading.picks
    if not capital_out or entries_held(farm) \
            or farm.trading.is_stopped() or not picks.enabled():
        return {"created": [], "skipped": [
            "entries held, stopped, or dynamic paper picks off"]
            if intents else []}
    by_key = {a["intent_key"]: a
              for a in capital_out.get("allocations") or []}
    created, skipped = [], []
    for intent in intents:
        alloc = by_key.get(intent.get("intent_key")) or {}
        dollars = float(alloc.get("dollars") or 0.0)
        if not dollars:
            skipped.append("%s: %s" % (intent.get("symbol"),
                                       alloc.get("reason") or "$0"))
            continue
        shadow = farm.one(
            "SELECT * FROM shadow_picks WHERE variant_id=? AND "
            "symbol=? AND signal_ts=?",
            (intent.get("variant_id"), intent.get("symbol"),
             intent.get("signal_ts")))
        if not shadow or shadow["state"] != "pending_fill":
            skipped.append("%s: signal was not waiting for its "
                           "next book/bar, so no retroactive paper "
                           "trade was invented" % intent.get("symbol"))
            continue
        lane = PAPER_LANES[shadow["lane"]]
        if farm.one("SELECT id FROM dynamic_picks WHERE lane=? AND "
                    "external_id=?", (lane, shadow["id"])):
            continue
        duplicate = _paper_duplicate(farm, shadow)
        if duplicate:
            if alloc.get("intent_id"):
                farm.ex("UPDATE capital_allocations SET dollars=0,"
                        "reason=? WHERE intent_id=? AND cycle_key=?",
                        ("$0: " + duplicate, alloc["intent_id"],
                         capital_out.get("cycle_key")))
            skipped.append("%s: %s" % (shadow["symbol"], duplicate))
            continue
        crew = []
        if shadow["lane"] == "kalshi":
            crew, refusal = _kalshi_crew(
                farm, shadow, intent, alloc, dollars, now)
            if refusal:
                if alloc.get("intent_id"):
                    farm.ex("UPDATE capital_allocations SET dollars=0,"
                            "reason=? WHERE intent_id=? AND cycle_key=?",
                            ("$0: " + refusal, alloc["intent_id"],
                             capital_out.get("cycle_key")))
                skipped.append("%s: %s" % (shadow["symbol"], refusal))
                continue
        numbers = {"strategy_variant_id": shadow["variant_id"],
                   "shadow_pick_id": shadow["id"],
                   "signal_ts": shadow["signal_ts"],
                   "sizing": intent.get("sizing"),
                   "source": shadow["source"],
                   "fee_schedule_version":
                   shadow["fee_schedule_version"],
                   "timeframe": "15m" if shadow["lane"] == "kalshi"
                   else "1d",
                   "allocation": alloc.get("reason"),
                   "evidence_dollars": (alloc.get("numbers") or {})
                   .get("room", {}).get("evidence"),
                   "judged_edge_bar": (alloc.get("numbers") or {}).get("judged_edge_bar"),
                   "learning": (alloc.get("numbers") or {}).get("learning"),
                   "intent": {k: intent.get(k) for k in (
                       "capacity_dollars", "expectancy_dollars",
                       "holding_days", "max_loss_dollars",
                       "loss_policy", "invalidation", "exit_plan")}}
        plan = {"loss_plan": intent.get("invalidation"),
                "exit_plan": intent.get("exit_plan"),
                "max_loss_dollars": round(dollars, 2),
                "planned_sells_automatic": True}
        if shadow["lane"] == "kalshi":
            # The same per-trade plan every Kalshi trade carries,
            # read by the same open-trade monitor: own stop,
            # profit, pause and time limit. Only the money is
            # paper; hold-to-settlement with no watching is gone.
            own = picks._plan(
                {"lane": lane, "dollars": dollars,
                 "contracts": intent.get("quantity"),
                 "price": shadow["decision_price"],
                 "edge": shadow["edge"], "calibrated_prob": None,
                 "timeframe": "15m", "asset": "BTC",
                 "spread": intent.get("spread"), "numbers": {},
                 "min_edge": numbers.get("judged_edge_bar"),
                 "learning_factor": ((numbers.get("learning") or {}).get("all_data_size_factor")),
                 "learning_extra_edge": ((numbers.get("learning") or {}).get("all_data_extra_edge")),
                 "learning_trail": (((numbers.get("learning") or {}).get("all_data") or {}).get("learning_trail")),
                 "learning_reason": alloc.get("reason"),
                 "liquidity": intent.get("capacity_dollars"),
                 "seconds_left": intent.get("seconds_left")},
                picks.effective_limits())
            own.update(plan)
            own["loss_plan"] = ("own stop near $%.2f lost, watched "
                                "every check; worst case the full "
                                "paper stake" % own["stop_loss_dollars"])
            own["exit_plan"] = (
                "Watched every check under its own plan: out near "
                "$%.2f lost, profit near $%.2f made, time limit "
                "near the close, otherwise settlement; planned "
                "sells automatic, kill emergency/manual only."
                % (own["stop_loss_dollars"], own["profit_dollars"]))
            plan = own
        why = ("Paper money in, evidence-sized: $%.2f from the main "
               "fake allowance for %s %s. %s Fill is %s; planned "
               "exit is automatic, kill is emergency/manual only."
               % (dollars, shadow["symbol"], shadow["side"],
                  alloc.get("reason") or "",
                  "the next recorded real book, only if that "
                  "ask still clears the 3-cent edge bar after "
                  "the exact taker fee"
                  if shadow["lane"] == "kalshi"
                  else "the next daily bar's open"))
        pid = farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "group_key,state,price,model_prob,calibrated_prob,edge,"
            "dollars,max_loss,expected,reason,numbers,external_id,"
            "plan,monitor_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?)",
            (now, lane, shadow["symbol"], shadow["variant_id"],
             shadow["side"], intent.get("correlation_group"),
             "pending", shadow["decision_price"],
             shadow["model_prob"], None,  # raw model is not calibrated
             shadow["edge"], round(dollars, 6), round(dollars, 6),
             round(float(intent.get("expectancy_dollars") or 0)
                   * dollars / float(intent["capacity_dollars"]), 6)
             if intent.get("capacity_dollars") else 0.0,
             why, json.dumps(numbers, default=str), shadow["id"],
             json.dumps(plan), "HOLD"))
        from .records import assign_trade_keeper, sync_trade_record
        assign_trade_keeper(farm.db, pid, now)
        for role, reason, role_numbers in crew:
            picks._role(pid, role, "pass", reason, role_numbers, now)
        picks._role(pid, "Sizing/Allocator", "pass", why,
                    {"dollars": dollars, "allocation": alloc}, now)
        if crew:
            picks._role(pid, "Exit Manager", "pass",
                        "Own exit plan set before entry, checked "
                        "again every check while the trade is in: "
                        + plan["exit_plan"], plan, now)
            picks._role(pid, "Paper Execution", "wait",
                        "Queued paper money only. It can only fill "
                        "on the next real book, and only if that "
                        "ask still clears the 3-cent bar after the "
                        "exact taker fee; never an instant "
                        "invented fill.",
                        {"decision_price": shadow["decision_price"],
                         "decision_ts": shadow["decision_ts"]}, now)
            for role in ("Grader", "Memory/Dreaming"):
                picks._role(pid, role, "not_reached",
                            "Not reached yet: the trade is not "
                            "finished, so grading and memory come "
                            "when it is.",
                            {"dollars": dollars,
                             "price": shadow["decision_price"]}, now)
        sync_trade_record(farm.db, pid, now)
        created.append({"pick_id": pid, "lane": lane,
                        "symbol": shadow["symbol"],
                        "dollars": round(dollars, 2)})
    return {"created": created, "skipped": skipped}


def _finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _paper_no_fill(farm, picks, r, why, numbers, now):
    """Main paper spends nothing and the reservation is released
    (money_truth only reserves pending/open rows). The shadow
    evidence row is never touched here."""
    farm.ex("UPDATE dynamic_picks SET state='no_fill',remaining=0,"
            "reason=? WHERE id=?", (why, r["id"]))
    picks._role(r["id"], "Paper Execution", "refuse", why,
                numbers or {}, now)
    return 1


def _kalshi_paper_fill(r, shadow, allowance=None):
    """The actual next book rechecked before main paper spends.

    The decision claim was model probability less ask less the
    quadratic taker fee a contract, strictly over 3 cents, and no
    new model is run at the fill book -- so the actual ask must
    still clear that same bar against that same model, with the
    EXACT taker_fee for the contracts that would really fill
    (centicent rounding in, not the unrounded formula). Timing is
    the tested next poll: after the decision, inside the lane's
    180-second freshness limit, before close. Processing time is
    not judged -- a valid book read late after a crash still fills
    on its own timestamps. Quantity is whole contracts capped by
    the shadow fill, the quantity really at the best ask, 150, and
    the allocated dollars, so thin depth fills partially and the
    rest of the reservation is released. Returns {"why": ...} to
    refuse, else the fill. The shadow row stands either way: live
    picks judged at 58c and 84c filled the shadow at 64c and 95c
    and main paper chased both; this is the guard that stops it.
    """
    price, prob = _finite(shadow["fill_price"]), \
        _finite(shadow["model_prob"])
    decided, filled, close = (_finite(shadow["decision_ts"]),
                              _finite(shadow["fill_ts"]),
                              _finite(shadow["signal_ts"]))
    saved = json.loads(r.get("numbers") or "{}") if isinstance(r.get("numbers"), str) else {}
    bar = saved.get("judged_edge_bar")
    bar = KALSHI_EDGE_BAR if bar is None else float(bar)
    numbers = {"shadow_pick_id": shadow["id"],
               "decision_price": shadow["decision_price"],
               "model_prob": prob, "fill_price": price,
               "decision_ts": decided, "fill_ts": filled,
               "close_ts": close, "edge_bar": bar}
    if price is None or not 0 < price < 1:
        return {"numbers": numbers, "why":
                "No fill: the next real book's price %r is not "
                "between 0 and 100 cents, so no fake money went "
                "in. The shadow evidence row is unchanged."
                % (shadow["fill_price"],)}
    if prob is None or not 0 <= prob <= 1:
        return {"numbers": numbers, "why":
                "No fill: the decision model probability %r is "
                "not a probability, so the %.1f-cent ask cannot "
                "be rejudged and no fake money went in. The "
                "shadow evidence row is unchanged."
                % (shadow["model_prob"], price * 100)}
    if decided is None or filled is None or close is None \
            or not decided < filled \
            <= decided + KALSHI_FILL_MAX_LATENCY_SECONDS \
            or filled >= close:
        return {"numbers": numbers, "why":
                "No fill: the next real book was %s seconds after "
                "the decision with %s seconds left, not the "
                "tested next poll (inside %.0f seconds, before "
                "close), so the decision model is stale against "
                "it and no fake money went in. The shadow "
                "evidence row is unchanged."
                % ("an unknown number of" if decided is None
                   or filled is None else "%.0f" % (filled - decided),
                   "an unknown number of" if close is None
                   or filled is None else "%.0f" % (close - filled),
                   KALSHI_FILL_MAX_LATENCY_SECONDS)}
    dollars = _finite(r["dollars"]) or 0.0
    depth = _finite(json.loads(shadow["numbers"] or "{}")
                    .get("fill_ask_qty"))
    # Real depth at the best ask and the allocated dollars only:
    # the $10 research row's quantity and a flat 150 cap used to
    # choke paper back to token size.
    if depth is None or depth <= 0:
        return {"numbers": numbers, "why":
                "No fill: real depth at the next book was not "
                "saved, so no quantity was invented."}
    caps = [dollars / (price + 0.07 * price * (1 - price))
            if dollars > 0 else 0.0, depth]
    qty = max(0, int(min(caps)))
    while qty and qty * price + taker_fee(qty, price) \
            > dollars + 1e-9:
        qty -= 1
    numbers.update(fill_ask_qty=depth, allocated_dollars=dollars,
                   latency_seconds=filled - decided,
                   seconds_left_at_fill=close - filled)
    if not qty:
        return {"numbers": numbers, "why":
                "No fill: not one whole contract fit the $%.2f "
                "allocated and the real depth at the %.1f-cent "
                "next book, so no fake money went in. The shadow "
                "evidence row is unchanged."
                % (dollars, price * 100)}
    fee = taker_fee(qty, price)
    edge = prob - price - fee / qty
    numbers.update(quantity=qty, fee=fee, edge_at_fill=edge)
    if edge <= bar:
        was = _finite(shadow["decision_price"])
        return {"numbers": numbers, "why":
                "No fill: the next real book asked %.1f cents%s "
                "when the model said %.1f%%, so after the exact "
                "$%.4f taker fee on %d contracts the edge was "
                "%.2f cents a contract, not over the %.2f-cent "
                "bar. No fake money went in and the reservation "
                "is released; the shadow evidence row keeps its "
                "unconditional fill."
                % (price * 100,
                   ", up from %.1f cents" % (was * 100)
                   if was is not None and price > was else
                   " against a %.1f-cent decision" % (was * 100)
                   if was is not None else "",
                   prob * 100, fee, qty, edge * 100,
                   bar * 100)}
    plan = json.loads(r.get("plan") or "{}") if isinstance(r.get("plan"), str) else {}
    bids = json.loads(shadow["numbers"] or "{}").get("fill_bids") or []
    if plan.get("stop_loss_dollars") and bids:
        cost = qty * price + fee; left = qty; proceeds = 0.0
        for pr, q in sorted(bids, reverse=True):
            take = min(left, float(q))
            if take > 0:
                proceeds += take * pr - taker_fee(take, pr); left -= take
            if left <= 0: break
        stop = float(plan["stop_loss_dollars"])
        if plan.get("dollars"): stop *= cost / float(plan["dollars"])
        if left > 0 or cost - proceeds >= stop:
            return {"numbers": numbers, "why": "No fill: already "
                    "inside its own stop on real buyers after fees."}
    return {"numbers": numbers, "quantity": qty, "fee": fee,
            "dollars": round(qty * price + fee, 6)}


def _coin_paper_fill(r, shadow):
    """The actual next daily open, only the tested plan's guards.

    As tested (coin_trades) the fill bar is the bar right after
    the signal bar, no more than 1.5 days later -- a missing-bar
    gap skips the trade outright -- at its open, with the venue
    taker fee plus the tested buffer. There is NO price-gap or
    edge bar in the tested rule, so none is invented here: a big
    overnight move is part of what the forward test is measuring,
    and refusing it would test a different strategy. The exit
    signal is not a fill guard either -- it is read on a closed
    bar, so knowing it at the entry open would be lookahead; the
    tested plan enters, then exits on that signal's next open.
    What is checked is that the fill really is that bar, at a
    positive price, with the tested costs stated.
    """
    price, filled, signal = (_finite(shadow["fill_price"]),
                             _finite(shadow["fill_ts"]),
                             _finite(shadow["signal_ts"]))
    numbers = {"shadow_pick_id": shadow["id"],
               "signal_ts": signal, "fill_ts": filled,
               "fill_price": price,
               "signal_close": shadow["decision_price"]}
    if price is None or price <= 0:
        return {"numbers": numbers, "why":
                "No fill: the next daily bar's open %r is not a "
                "positive price, so no fake money went in. The "
                "shadow evidence row is unchanged."
                % (shadow["fill_price"],)}
    if signal is None or filled is None \
            or not signal < filled <= signal + DAY * 1.5:
        return {"numbers": numbers, "why":
                "No fill: the fill bar is %s days after the "
                "signal bar, not the tested next bar (inside "
                "1.5 days), so the tested plan never took this "
                "trade and no fake money went in. The shadow "
                "evidence row is unchanged."
                % ("an unknown number of" if signal is None
                   or filled is None
                   else "%.1f" % ((filled - signal) / DAY),)}
    n = json.loads(shadow["numbers"] or "{}")
    fee_f, buffer = (_finite(n.get("taker_fee_fraction")),
                     _finite(n.get("taker_buffer_fraction")))
    dollars = _finite(r["dollars"]) or 0.0
    if fee_f is None or buffer is None or fee_f < 0 or buffer < 0 \
            or fee_f + buffer >= 1 or dollars <= 0:
        return {"numbers": numbers, "why":
                "No fill: the tested taker fee/buffer or the "
                "allocated paper money is missing or impossible "
                "(fee %r, buffer %r, $%.2f), so no fake money "
                "went in on invented costs. The shadow evidence "
                "row is unchanged."
                % (n.get("taker_fee_fraction"),
                   n.get("taker_buffer_fraction"), dollars)}
    qty = dollars / (price * (1 + fee_f + buffer))
    numbers.update(quantity=qty, taker_fee_fraction=fee_f,
                   taker_buffer_fraction=buffer)
    return {"numbers": numbers, "quantity": qty,
            "fee": qty * price * fee_f, "dollars": dollars}


def sync_shadow_paper(farm, now):
    """Pending paper fills on the signal's own next book/bar, the
    actual fill rechecked first (above); open paper settles on
    its planned exit, hold or stop or not. A pending entry under
    the hold / Emergency Stop fills nothing."""
    picks = farm.trading.picks
    changed = 0
    for r in farm.q("SELECT * FROM dynamic_picks WHERE lane IN "
                    "('shadow-kalshi','shadow-coins') AND state IN "
                    "('pending','open') ORDER BY id"):
        shadow = farm.one("SELECT * FROM shadow_picks WHERE id=?",
                          (r["external_id"],))
        if not shadow:
            if r["state"] == "pending":
                changed += _paper_no_fill(
                    farm, picks, r,
                    "No fill: the saved signal behind this trade is "
                    "missing, so the reservation was released.",
                    {}, now)
            else:
                farm.ex("UPDATE dynamic_picks SET monitor_state='PAUSE',"
                        "reason=? WHERE id=?",
                        ("Result missing: the saved signal behind "
                         "this open trade is missing. It stays open "
                         "and visible; no result was invented.",
                         r["id"]))
            continue
        if r["state"] == "pending" and (entries_held(farm)
                                        or farm.trading.is_stopped()):
            changed += _paper_no_fill(
                farm, picks, r,
                "Cancelled before any fill: entries are held or "
                "Emergency Stop is on. No fake money went in.",
                {}, now)
            continue
        if r["state"] == "pending" and shadow["state"] == "no_fill":
            changed += _paper_no_fill(
                farm, picks, r,
                "No fill: the next real book/bar could not fill "
                "it, so no fake money went in.", {}, now)
            continue
        if r["state"] == "pending" and shadow["lane"] == "coins" \
                and shadow.get("fill_price") is None:
            # A missing-bar gap makes coin_trades skip the trade,
            # so the shadow row stays pending_fill for ever; once
            # a closed bar past the tested window proves the next
            # bar never came, the reservation is released instead
            # of held. No bar yet is just late data, and waits.
            nxt = farm.one(
                "SELECT ts FROM shadow_daily_candles WHERE "
                "source=? AND symbol=? AND ts>? AND ts+?<=? "
                "ORDER BY ts LIMIT 1",
                (shadow["source"], shadow["symbol"],
                 shadow["signal_ts"], DAY, now))
            if nxt and nxt["ts"] > shadow["signal_ts"] + DAY * 1.5:
                changed += _paper_no_fill(
                    farm, picks, r,
                    "No fill: the next closed daily bar is %.1f "
                    "days after the signal bar, past the tested "
                    "1.5-day window, so the tested plan skipped "
                    "this trade and no fake money went in. The "
                    "shadow evidence row is unchanged."
                    % ((nxt["ts"] - shadow["signal_ts"]) / DAY,),
                    {"shadow_pick_id": shadow["id"],
                     "signal_ts": shadow["signal_ts"],
                     "next_bar_ts": nxt["ts"]}, now)
                continue
        if r["state"] == "pending" \
                and shadow.get("fill_price") is not None:
            fill = (_kalshi_paper_fill(
                        r, shadow,
                        picks.effective_limits().get("allowance"))
                    if shadow["lane"] == "kalshi"
                    else _coin_paper_fill(r, shadow))
            if fill.get("why"):
                changed += _paper_no_fill(farm, picks, r, fill["why"],
                                          fill["numbers"], now)
                continue
            price, qty = shadow["fill_price"], fill["quantity"]
            dollars, fee = fill["dollars"], fill["fee"]
            farm.ex("UPDATE dynamic_picks SET state='open',dollars=?,"
                    "contracts=?,filled=?,remaining=?,avg_price=?,"
                    "fee=?,fill_ts=?,max_loss=? WHERE id=?",
                    (dollars, qty, qty, qty, price, fee,
                     shadow["fill_ts"], dollars, r["id"]))
            picks._role(r["id"], "Paper Execution", "pass",
                        "Filled on the signal's own next %s, the "
                        "actual fill rechecked first: %g at %s, "
                        "$%.2f fake money in, fee $%.4f."
                        % ("book" if shadow["lane"] == "kalshi"
                           else "daily bar open", qty,
                           ("%.1f cents" % (price * 100))
                           if shadow["lane"] == "kalshi"
                           else "$%.4f" % price, dollars, fee),
                        fill["numbers"], now)
            r = farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                         (r["id"],))
            changed += 1
        if r["state"] == "open" and shadow["state"] == "closed":
            if shadow["lane"] == "kalshi":
                left = r["filled"] if r.get("remaining") is None else r["remaining"]
                cost = (r["filled"] * r["avg_price"] + (r["fee"] or 0)) * left / r["filled"]
                pnl = round((r.get("pnl") or 0) + (left if shadow["exit_price"] else 0.0) - cost, 6)
                exit_fee = r.get("exit_fee") or 0.0
            else:
                n = json.loads(shadow["numbers"] or "{}")
                fee_f = n.get("taker_fee_fraction") or 0.0
                cost = fee_f + (n.get("taker_buffer_fraction") or 0.0)
                left = r["filled"] if r.get("remaining") is None else r["remaining"]
                share = left / r["filled"] if r["filled"] else 0
                pnl = round((r.get("pnl") or 0) + (r["dollars"] or 0.0) * share * (
                    shadow["exit_price"] * (1 - cost)
                    / (r["avg_price"] * (1 + cost)) - 1), 6)
                exit_fee = round((r.get("exit_fee") or 0) + left * shadow["exit_price"]
                                 * fee_f, 6)
            farm.ex("UPDATE dynamic_picks SET exit_fee=? WHERE id=?",
                    (exit_fee, r["id"]))
            r["pnl"] = pnl
            picks._finish(
                r, now,
                ("Settled at the end: %s %s finished $%.2f "
                 "after fees on $%.2f fake money."
                 if shadow["lane"] == "kalshi" else
                 "Planned exit, automatic: %s %s finished $%.2f "
                 "after fees on $%.2f fake money.")
                % (r["symbol"], r["side"], pnl, r["dollars"] or 0.0))
            changed += 1
    return changed


def shadow_cycle(farm, now=None, result=None, allow_fetch=False):
    """Grade, judge this cycle's Kalshi book, run the daily lanes,
    fill/settle paper, allocate new signals. A stopped farm grades
    and settles planned exits, and judges nothing new."""
    now = time.time() if now is None else now
    ensure_variants(farm, now)
    out = {"graded": grade_kalshi_shadow(farm, now),
           "kalshi": None, "fetch": None, "coins": []}
    if farm.trading.is_stopped():
        out["paper_synced"] = sync_shadow_paper(farm, now)
        out["skipped"] = ("Emergency Stop: grading and planned "
                          "exits only, no new paper.")
        # No learning_cycle here: the HISTORY/RECORDS crew runs
        # it on its own pass (architecture.history_cycle); a
        # picking cycle never does history work.
        out["learning"] = {"skipped": "history crew runs it"}
        return out
    out["kalshi"] = kalshi_decision(farm, result, now)
    if allow_fetch:
        out["fetch"] = refresh_daily_one(farm, now)
    out["coins"] = [coin_lane(farm, COIN_VOL, LIQUID10, now),
                    coin_lane(farm, COIN_SMA, CORE3, now)]
    # The HISTORY/RECORDS crew's learning pass runs separately
    # (Records Keeper background pass -> architecture
    # .history_cycle, about every 10 minutes): prior closed
    # outcomes become bounded adjustments there, and Risk below
    # reads the adjustments that pass already fed back. This
    # picking cycle does no history work itself.
    out["learning"] = {"skipped": "history crew runs it"}
    # Shadow rows are already written and stand whatever this
    # answers: independent Risk and the shared risk allocator
    # judge every new pick's capital intent together, and the $0
    # (held, benched, no edge, caps) is written down, not silent.
    out["paper_synced"] = sync_shadow_paper(farm, now)
    intents = ([out["kalshi"]["intent"]]
               if out["kalshi"] and out["kalshi"].get("intent")
               else [])
    for lane in out["coins"]:
        intents += lane.get("intents", [])
    out["capital"] = capital.allocate(
        farm, intents, now=now,
        cycle_key="shadow-%s" % now) if intents else None
    out["paper"] = create_shadow_paper(farm, intents,
                                       out["capital"], now)
    out["verdicts"] = verdicts(farm)
    return out
