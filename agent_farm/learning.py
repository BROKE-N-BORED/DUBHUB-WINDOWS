"""Exact learning from shadow outcomes. Proof-safe, paper only.

Blueprint step 6 of the 2026-12-15 setup audit.  This module is
the replacement for pooled lane+rule+timeframe multipliers:

* ``learning_outcomes`` is one independent outcome per
  variant + market/campaign, keyed by the market ticker and its
  signal/close time (coins: coin + signal bar; legacy Kalshi:
  ticker; legacy coins: campaign, else coin + signal bucket).
  Grading time is never part of a key, so one window graded in
  pieces is one outcome and many windows graded in one pass stay
  many.  Taken, refused, no-fill, no-edge, no-model and pending
  are distinguished; a grade that does not exist is reported
  overdue, never invented.  Legacy dynamic picks are labelled
  ``legacy:...`` and, because the old shadow path was inexact and
  its variants were never registered, legacy rows can never
  derive an adjustment.
* A band is decision-time features only -- instrument, side,
  regime if recorded, price/edge/volatility/spread/time bands.
  Refusal reason, fill quality and latency are stored on the
  outcome but kept out of the band: they are not known when a
  future decision is made, so using them would be leakage.
  Unrecorded features say ``unrecorded``; nothing is guessed
  (the shadow lanes record no regime, daily coins record no
  edge or volatility, and coin price is scale-free).
* Adjustments are bounded, versioned risk adjustments per exact
  variant + band (bench, shrink, extra edge, promote-candidate),
  never edits to an immutable pre-registered variant and never
  a proof.  ``promote_candidate`` only flags a variant for a
  proof review; control.py alone qualifies capital, and nothing
  here writes the registry, proof records, settings or money
  tables.  A strategy idea becomes a new shadow variant
  *proposal* (``learning_variant_proposals``), not a v1 edit.
* Nothing is derived until the pre-declared settings below are
  typed.  A candidate is fitted on the earlier independent
  outcomes only and must then improve the later, unseen
  outcomes in a chronological out-of-sample replay before it
  can be active; an in-sample-only tweak is stored rejected.
  Decay benching is the one protective exception to fitting:
  the band is declared in advance, the recent shadow window is
  data the proof never saw, and breaching it benches the variant
  until a newer proof record actually qualifies it again.

Pre-declared settings (all required; untyped means learning
changes nothing and says so):

    learning_min_independent_outcomes   train outcomes, >= 10
    learning_min_oos_outcomes           unseen outcomes, >= 5
    learning_bench_expectancy_fraction  e.g. -0.10 (pnl / dollars)
    learning_shrink_expectancy_fraction e.g. -0.02, above bench
    learning_promote_expectancy_fraction e.g. 0.05, above zero
    learning_decay_window_outcomes      recent outcomes, >= 5
    learning_decay_expectancy_fraction  below zero

Integrator API:

    learning_cycle(farm, now=None) -> dict
        Sync the ledger, derive/replay adjustments, apply decay.
        Local DB only, no provider request, idempotent.  Safe to
        call every cycle after shadow grading, held or not.
    adjustment_for(farm, variant_id, features) -> dict
        What Risk/the allocator must apply to one future
        candidate: ``bench``, ``size_factor``, ``extra_edge``,
        ``promote_candidate``, ``band_key``, ``reason`` and
        ``numbers`` (ready to store on the pick).  Features is a
        dict with symbol, side and whatever decision-time numbers
        exist (price/decision_price, edge, vol_1h/volatility in
        per-square-root-second units, spread, seconds_left,
        regime, timeframe, lane).  Read-only once the schema
        exists; it does not sync or refit.  Shadow recording must
        keep running even when benched, or no fresh evidence can
        ever arrive.
    sync_ledger(farm, now=None) -> dict
    learning_settings(farm) -> (values or None, plain reason)
    band_key_for(features, lane=None, timeframe=None) -> str
    propose_shadow_variant(farm, base, change, evidence) -> dict
"""
import hashlib
import json
import math
import time

LEARNING_VERSION = "exact-learning-v1"
DAY = 86400.0
DECAY_BAND = "decay:*"
SHRINK_FACTOR = 0.5
MILD_SHRINK_FACTOR = 0.75
EXTRA_EDGE = 0.02
MAX_EXTRA_EDGE = 0.05

SETTING_NAMES = {
    "min_independent": "learning_min_independent_outcomes",
    "min_oos": "learning_min_oos_outcomes",
    "bench": "learning_bench_expectancy_fraction",
    "shrink": "learning_shrink_expectancy_fraction",
    "promote": "learning_promote_expectancy_fraction",
    "decay_window": "learning_decay_window_outcomes",
    "decay": "learning_decay_expectancy_fraction",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_outcomes(
 outcome_key TEXT PRIMARY KEY, variant_id TEXT, lane TEXT,
 symbol TEXT, instrument TEXT, market_key TEXT, source_kind TEXT,
 outcome_kind TEXT, state TEXT, side TEXT, signal_ts REAL,
 decision_ts REAL, exit_ts REAL, regime TEXT, price REAL,
 price_band TEXT, edge REAL, edge_band TEXT, vol REAL,
 vol_band TEXT, spread REAL, spread_band TEXT, seconds_left REAL,
 time_band TEXT, band_key TEXT, refusal_reason TEXT,
 fill_ts REAL, fill_price REAL, latency_seconds REAL,
 fill_quality TEXT, quantity REAL, dollars REAL, fee REAL,
 pnl REAL, pnl_fraction REAL, model_prob REAL, base_edge_bar REAL,
 features TEXT, record_ids TEXT, first_seen REAL, updated REAL);
CREATE INDEX IF NOT EXISTS learning_outcomes_variant
 ON learning_outcomes(variant_id, band_key, signal_ts);
CREATE INDEX IF NOT EXISTS learning_outcomes_shadow_closed
 ON learning_outcomes(source_kind, outcome_kind, state, variant_id,
 signal_ts);
CREATE TABLE IF NOT EXISTS learning_adjustments(
 id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE, variant_id TEXT,
 band_key TEXT, kind TEXT, status TEXT, version INTEGER,
 size_factor REAL, extra_edge REAL, train_n INTEGER, oos_n INTEGER,
 train_expectancy_fraction REAL, oos_expectancy_fraction REAL,
 oos_unadjusted_dollars REAL, oos_adjusted_dollars REAL,
 evidence TEXT, reason TEXT, created REAL, updated REAL);
CREATE INDEX IF NOT EXISTS learning_adjustments_variant_status
 ON learning_adjustments(variant_id, status, band_key);
CREATE TABLE IF NOT EXISTS learning_variant_proposals(
 proposal_id TEXT PRIMARY KEY, base_variant_id TEXT,
 proposed_variant_id TEXT, change TEXT, evidence TEXT,
 status TEXT, created REAL, updated REAL);
"""
_TABLES = ("learning_outcomes", "learning_adjustments",
           "learning_variant_proposals")
_COLUMNS = (
    "outcome_key variant_id lane symbol instrument market_key "
    "source_kind outcome_kind state side signal_ts decision_ts "
    "exit_ts regime price price_band edge edge_band vol vol_band "
    "spread spread_band seconds_left time_band band_key "
    "refusal_reason fill_ts fill_price latency_seconds fill_quality "
    "quantity dollars fee pnl pnl_fraction model_prob base_edge_bar "
    "features record_ids first_seen updated").split()


def ensure_schema(farm):
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name IN (?,?,?)", _TABLES).fetchone()[0]
        farm.db.execute(
            "CREATE TABLE IF NOT EXISTS learning_reviews("
            "id INTEGER PRIMARY KEY, ts REAL, sources TEXT, "
            "settings_before TEXT, settings_after TEXT, plain TEXT)")
        if have == len(_TABLES):
            # Existing database: the aggregate indexes (v2.4.7,
            # audit §2.6) still have to land -- SCHEMA below only
            # runs when a table is missing. EXPLAIN on the
            # 2026-12-18 copy showed adjustment_for's variant /
            # status / band lookup and the closed-shadow scan
            # running full scans before these existed.
            farm.db.execute(
                "CREATE INDEX IF NOT EXISTS "
                "learning_outcomes_shadow_closed ON "
                "learning_outcomes(source_kind, outcome_kind, "
                "state, variant_id, signal_ts)")
            farm.db.execute(
                "CREATE INDEX IF NOT EXISTS "
                "learning_adjustments_variant_status ON "
                "learning_adjustments(variant_id, status, band_key)")
            return
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def _exists(farm, table):
    return bool(farm.one("SELECT name FROM sqlite_master WHERE "
                         "type='table' AND name=?", (table,)))


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _json(text):
    try:
        out = json.loads(text or "{}")
        return out if isinstance(out, dict) else {}
    except (TypeError, ValueError):
        return {}


def _num(value):
    try:
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _first(d, *names):
    for name in names:
        if d.get(name) is not None:
            return d[name]
    return None


# -- exact decision-time bands ---------------------------------------------

def _price_band(price):
    if price is None:
        return "unrecorded"
    if 0 <= price <= 1:
        low = min(int(price * 10), 9) * 10
        return "%02d-%02dc" % (low, low + 10)
    return "spot-scale-free"


def _edge_band(edge):
    if edge is None:
        return "unrecorded"
    for limit, label in ((0.0, "edge<=0"), (0.03, "0-3c"),
                         (0.06, "3-6c"), (0.10, "6-10c")):
        if edge <= limit:
            return label
    return ">10c"


def _vol_band(vol):
    """Volatility is per square-root second (trading.realized_vol);
    the band is its one-hour equivalent, said in the label."""
    if vol is None:
        return "unrecorded"
    hourly = abs(vol) * 60.0
    for limit, label in ((0.002, "vol1h<0.2%"), (0.005, "vol1h0.2-0.5%"),
                         (0.01, "vol1h0.5-1%")):
        if hourly < limit:
            return label
    return "vol1h>=1%"


def _spread_band(spread):
    if spread is None:
        return "unrecorded"
    for limit, label in ((0.0, "spread<=0"), (0.01, "spread0-0.01"),
                         (0.03, "spread0.01-0.03"),
                         (0.06, "spread0.03-0.06")):
        if spread <= limit:
            return label
    return "spread>0.06"


def _time_band(seconds_left, timeframe=None):
    if seconds_left is not None and seconds_left >= 0:
        for limit, label in ((120, "left<2m"), (300, "left2-5m"),
                             (600, "left5-10m"), (900, "left10-15m"),
                             (3600, "left15-60m"), (86400, "left1-24h")):
            if seconds_left <= limit:
                return label
        return "left>1d"
    return str(timeframe) if timeframe else "unrecorded"


def instrument_for(symbol, lane=None):
    """Kalshi tickers are unique per window, so the exact series is
    the instrument; a coin is itself.  The full symbol stays on
    the outcome either way."""
    symbol = str(symbol or "unrecorded")
    return symbol.split("-")[0] if lane == "kalshi" else symbol


def band_components(features, lane=None, timeframe=None):
    f = features or {}
    lane = lane or f.get("lane")
    price = _num(_first(f, "price", "decision_price", "ask"))
    edge = _num(f.get("edge"))
    vol = _num(_first(f, "vol", "vol_1h", "volatility"))
    spread = _num(f.get("spread"))
    left = _num(_first(f, "seconds_left", "time_left"))
    return {
        "instrument": f.get("instrument")
        or instrument_for(f.get("symbol"), lane),
        "side": str(f.get("side") or "unrecorded"),
        # "15m window" is the old path's label, not a regime.
        "regime": (str(_first(f, "regime", "market_state"))
                   if _first(f, "regime", "market_state")
                   and not str(_first(f, "regime", "market_state"))
                   .endswith(" window") else "unrecorded"),
        "price": _price_band(price), "edge": _edge_band(edge),
        "vol": _vol_band(vol), "spread": _spread_band(spread),
        "time": _time_band(left, timeframe or f.get("timeframe")),
    }


def band_key_for(features, lane=None, timeframe=None, exclude=()):
    parts = band_components(features, lane, timeframe)
    return "|".join("%s=%s" % (k, parts[k]) for k in
                    ("instrument", "side", "regime", "price", "edge",
                     "vol", "spread", "time") if k not in exclude)


def _row_band(row, exclude=()):
    parts = {"instrument": row.get("instrument"),
             "side": row.get("side") or "unrecorded",
             "regime": row.get("regime") or "unrecorded",
             "price": row.get("price_band"), "edge": row.get("edge_band"),
             "vol": row.get("vol_band"), "spread": row.get("spread_band"),
             "time": row.get("time_band")}
    return "|".join("%s=%s" % (k, parts[k]) for k in
                    ("instrument", "side", "regime", "price", "edge",
                     "vol", "spread", "time") if k not in exclude)


# -- the exact outcome ledger ----------------------------------------------

def _registry(farm):
    out = {}
    for r in _rows(farm, "SELECT * FROM strategy_registry"):
        params = _json(r.get("parameters"))
        r["_base_edge_bar"] = _num(_first(
            params, "edge_after_fee_gt", "min_edge", "edge_bar"))
        out[r["variant_id"]] = r
    return out


def _stamp(value):
    n = _num(value)
    return "%.6f" % n if n is not None else str(value)


def _outcome(base, features, lane, timeframe):
    parts = band_components(dict(features, symbol=base["symbol"],
                                 side=base.get("side")), lane, timeframe)
    base.update(
        instrument=parts["instrument"], regime=parts["regime"],
        price_band=parts["price"], edge_band=parts["edge"],
        vol_band=parts["vol"], spread_band=parts["spread"],
        time_band=parts["time"],
        band_key="|".join("%s=%s" % (k, parts[k]) for k in
                          ("instrument", "side", "regime", "price",
                           "edge", "vol", "spread", "time")))
    return base


def _book_spread(numbers):
    """Yes ask + no ask - 1 is the side's ask-bid spread (no ask
    is one minus the yes bid); coins carry their tested buffer."""
    yes, no = numbers.get("yes") or {}, numbers.get("no") or {}
    if yes.get("ask") is not None and no.get("ask") is not None:
        return round(float(yes["ask"]) + float(no["ask"]) - 1.0, 6)
    return _num(numbers.get("taker_buffer_fraction"))


def _refused_kalshi_grade(row, side, best, results):
    """The would-be per-contract outcome of a refused Kalshi
    shadow decision, graded once its window's settled result is
    recorded: (1 if the decision's best side won else 0) less the
    decision ask less the exact taker fee on one contract -- the
    counterfactual arithmetic this module grades Polymarket
    candidates with, at the decision's own recorded terms. None
    while the window is unsettled or the decision carried no
    usable ask: no grade is invented."""
    if side not in ("yes", "no"):
        return None
    ask = _num(best.get("ask"))
    if ask is None or not 0 < ask < 1:
        return None
    result = results.get(row["symbol"])
    if result not in ("yes", "no"):
        return None
    from .trading import taker_fee
    return round((1.0 if result == side else 0.0) - ask
                 - taker_fee(1, ask), 6)


def _shadow_rows(farm, registry):
    """Decisions first, picks over them: a judged window with a
    pick is one outcome, not two."""
    out = {}
    # Settled Kalshi window results by ticker, read once per
    # sync, for grading the registered lanes' refused decisions
    # (see _refused_kalshi_grade). A window with no recorded
    # result yet grades nothing. Before this grading existed the
    # refused rows reached the ledger with pnl None forever, so
    # the edge analyst's registered record held taken trades
    # only and its bar, once raised, could never be revised by
    # the refusals it caused -- the lane sealed itself shut.
    results = {}
    if _exists(farm, "kalshi_windows"):
        results = {r["ticker"]: r["result"] for r in _rows(
            farm, "SELECT ticker, result FROM kalshi_windows "
                  "WHERE result IN ('yes','no')")}
    for r in _rows(farm, "SELECT * FROM shadow_decisions"):
        n = _json(r.get("numbers"))
        reg = registry.get(r["variant_id"]) or {}
        lane = reg.get("lane") or "kalshi"
        sides = [(s, n[s]) for s in ("yes", "no")
                 if isinstance(n.get(s), dict)]
        side, best = max(sides, key=lambda x: _num(x[1].get("edge"))
                         if _num(x[1].get("edge")) is not None else -9,
                         default=(None, {}))
        verdict = r.get("verdict") or "refused"
        kind = {"shadow_pick": "pending", "no_edge": "no_edge",
                "no_model": "no_model"}.get(verdict, "refused")
        market = "%s|%s" % (r["symbol"], _stamp(r["decision_key"]))
        # The bar recorded on the decision itself is the bar that
        # judged it (the edge analyst's value in force at the
        # time), so the analyst's refusal filter reads the bar's
        # own refusals; the registry's registered parameter is
        # only the fallback for decisions recorded before the bar
        # was stamped on them.
        bar_then = _num(n.get("edge_bar"))
        base = {
            "outcome_key": "%s|%s" % (r["variant_id"], market),
            "variant_id": r["variant_id"], "lane": lane,
            "symbol": r["symbol"], "market_key": market,
            "source_kind": "shadow", "outcome_kind": kind,
            "state": verdict, "side": side,
            "signal_ts": _num(r["decision_key"]),
            "decision_ts": r.get("ts"), "price": _num(best.get("ask")),
            "edge": _num(best.get("edge")), "vol": _num(n.get("vol_1h")),
            "spread": _book_spread(n),
            "seconds_left": _num(n.get("seconds_left")),
            "model_prob": _num(best.get("chance")),
            "base_edge_bar": (bar_then if bar_then is not None
                              else reg.get("_base_edge_bar")),
            "refusal_reason": (n.get("model_why") or verdict)
            if kind != "pending" else "",
            "features": json.dumps(n, default=str),
            "record_ids": json.dumps({"shadow_decision": market})}
        if kind == "no_edge" and lane == "kalshi":
            would = _refused_kalshi_grade(r, side, best, results)
            if would is not None:
                base["pnl"] = would
        feats = {"price": base["price"], "edge": base["edge"],
                 "vol": base["vol"], "spread": base["spread"],
                 "seconds_left": base["seconds_left"],
                 "regime": _first(n, "regime", "market_state")}
        out[base["outcome_key"]] = _outcome(base, feats, lane,
                                            reg.get("timeframe"))
    for r in _rows(farm, "SELECT * FROM shadow_picks ORDER BY id"):
        n = _json(r.get("numbers"))
        reg = registry.get(r["variant_id"]) or {}
        lane = r.get("lane") or reg.get("lane")
        market = "%s|%s" % (r["symbol"], _stamp(r["signal_ts"]))
        state = r.get("state") or ""
        kind = {"closed": "taken", "open": "taken",
                "no_fill": "no_fill",
                "pending_fill": "pending"}.get(state, "pending")
        latency = _num(n.get("latency_seconds"))
        if latency is None and r.get("fill_ts") and r.get("decision_ts"):
            latency = float(r["fill_ts"]) - float(r["decision_ts"])
        if state == "no_fill":
            quality = "no fill; none was invented"
        elif r.get("fill_price") is not None:
            quality = "filled at %s" % r["fill_price"]
            if lane == "kalshi" and r.get("decision_price") is not None:
                quality += ("; next-book move %+.4f against the "
                            "decision ask" % (float(r["fill_price"])
                                               - float(r["decision_price"])))
            if latency is not None:
                quality += "; latency %.0fs" % latency
        else:
            quality = "not filled yet"
        dollars, pnl = _num(r.get("dollars")), _num(r.get("pnl"))
        old = out.get("%s|%s" % (r["variant_id"], market)) or {}
        base = {
            "outcome_key": "%s|%s" % (r["variant_id"], market),
            "variant_id": r["variant_id"], "lane": lane,
            "symbol": r["symbol"], "market_key": market,
            "source_kind": "shadow", "outcome_kind": kind,
            "state": state, "side": r.get("side"),
            "signal_ts": r.get("signal_ts"),
            "decision_ts": r.get("decision_ts"),
            "exit_ts": r.get("exit_ts"),
            "price": _num(r.get("decision_price")),
            "edge": _num(r.get("edge")), "vol": _num(n.get("vol_1h")),
            "spread": _book_spread(n),
            "seconds_left": _num(n.get("seconds_left")),
            "refusal_reason": r.get("reason") or ""
            if kind == "no_fill" else "",
            "fill_ts": r.get("fill_ts"), "fill_price": r.get("fill_price"),
            "latency_seconds": latency, "fill_quality": quality,
            "quantity": r.get("quantity"), "dollars": dollars,
            "fee": r.get("fee"), "pnl": pnl,
            "pnl_fraction": round(pnl / dollars, 8)
            if kind == "taken" and state == "closed" and pnl is not None
            and dollars else None,
            "model_prob": r.get("model_prob"),
            "base_edge_bar": reg.get("_base_edge_bar"),
            "features": json.dumps(
                dict(n, source=r.get("source"),
                     fee_schedule_version=r.get("fee_schedule_version"),
                     reason=r.get("reason")), default=str),
            "record_ids": json.dumps(
                {"shadow_pick": r.get("id"),
                 "shadow_decision": market if old else None})}
        feats = {"price": base["price"], "edge": base["edge"],
                 "vol": base["vol"], "spread": base["spread"],
                 "seconds_left": base["seconds_left"],
                 "regime": _first(n, "regime", "market_state")}
        out[base["outcome_key"]] = _outcome(base, feats, lane,
                                            reg.get("timeframe"))
    return out


def _timeframe_seconds(text, numbers):
    n = _num((numbers or {}).get("timeframe_seconds"))
    if n:
        return n
    m = str(text or "").strip().lower()
    units = {"m": 60, "h": 3600, "d": 86400}
    if m and m[-1] in units and m[:-1].isdigit():
        return int(m[:-1]) * units[m[-1]]
    return 3600.0


def legacy_market_key(row):
    """One legacy market/campaign, never grading time.  Shared by
    the ledger and Dreaming's _independent so they cannot drift."""
    n = _json(row.get("numbers"))
    lane, symbol = row.get("lane"), str(row.get("symbol") or "?")
    if lane == "kalshi":
        return symbol
    if lane == "coins" and row.get("external_id"):
        return "campaign:%s" % row["external_id"]
    step = _timeframe_seconds(n.get("timeframe"), n)
    return "%s|%d" % (symbol, int((row.get("created") or 0) // step))


def _legacy_rows(farm):
    graded = [r for r in _rows(farm, "SELECT * FROM dynamic_picks "
                                     "ORDER BY id")
              if r.get("lane") not in ("shadow-kalshi", "shadow-coins")
              and ((r.get("state") == "settled" and r.get("pnl") is not None)
              or (r.get("state") in ("refused", "no_fill")
                  and r.get("shadow_pnl") is not None))]
    rank = {"settled": 3, "no_fill": 2, "refused": 1}
    best, ids = {}, {}
    for r in graded:
        n = _json(r.get("numbers"))
        tf = str(n.get("timeframe")
                 or ("15m" if r.get("lane") == "kalshi" else "unknown"))
        variant = "legacy:%s:%s:%s" % (r.get("lane"),
                                       r.get("rule") or "unknown", tf)
        key = "%s|%s" % (variant, legacy_market_key(r))
        ids.setdefault(key, []).append(r.get("id"))
        old = best.get(key)
        if old is None or (rank.get(r["state"], 0), r.get("created") or 0) \
                >= (rank.get(old[0]["state"], 0), old[0].get("created") or 0):
            best[key] = (r, variant, tf)
    out = {}
    for key, (r, variant, tf) in best.items():
        n = _json(r.get("numbers"))
        taken = r["state"] == "settled"
        base = {
            "outcome_key": key, "variant_id": variant,
            "lane": r.get("lane"), "symbol": r.get("symbol"),
            "market_key": legacy_market_key(r), "source_kind": "legacy",
            "outcome_kind": "taken" if taken else r["state"],
            "state": r["state"], "side": r.get("side"),
            "signal_ts": r.get("created"), "decision_ts": r.get("created"),
            "price": _num(r.get("price")), "edge": _num(r.get("edge")),
            "vol": _num(_first(n, "volatility", "vol", "vol_1h")),
            "spread": _num(n.get("spread")),
            "seconds_left": _num(n.get("seconds_left")),
            "refusal_reason": "" if taken else (r.get("reason") or ""),
            "fill_ts": r.get("fill_ts"), "fill_price": r.get("avg_price"),
            "latency_seconds": (float(r["fill_ts"]) - float(r["created"]))
            if r.get("fill_ts") and r.get("created") else None,
            "fill_quality": "legacy record; old shadow path was inexact",
            "quantity": r.get("filled"), "dollars": _num(r.get("dollars")),
            "fee": (r.get("fee") or 0) + (r.get("exit_fee") or 0),
            "pnl": _num(r.get("pnl") if taken else r.get("shadow_pnl")),
            "pnl_fraction": None,   # inexact units never adjust capital
            "model_prob": _first(r, "calibrated_prob", "model_prob"),
            "features": json.dumps(
                dict(n, legacy=True, grading_ts=r.get("outcome_ts"),
                     shadow_result=r.get("shadow_result")), default=str),
            "record_ids": json.dumps({"dynamic_picks": ids[key]})}
        feats = {"price": base["price"], "edge": base["edge"],
                 "vol": base["vol"], "spread": base["spread"],
                 "seconds_left": base["seconds_left"],
                 "regime": _first(n, "regime", "market_state")}
        out[key] = _outcome(base, feats, r.get("lane"), tf)
    return out


def _overdue(farm, now):
    items = []
    for r in _rows(farm, "SELECT * FROM learning_outcomes WHERE "
                         "source_kind='shadow'"):
        why = None
        signal = r.get("signal_ts") or 0
        if r["lane"] == "kalshi" and r["outcome_kind"] == "pending" \
                and now > signal + 300:
            why = "window closed with no fill/no-fill grade"
        elif r["lane"] == "kalshi" and r["state"] == "open" \
                and now > signal + 3600:
            why = "settled window still open in shadow"
        elif r["lane"] == "coins" and r["outcome_kind"] == "pending" \
                and now > signal + 2 * DAY:
            why = "daily signal has no next-bar fill grade"
        if why:
            items.append({"variant_id": r["variant_id"],
                          "symbol": r["symbol"], "state": r["state"],
                          "signal_ts": signal, "why": why})
    legacy = {}
    for r in _rows(farm, "SELECT * FROM dynamic_picks WHERE state IN "
                         "('refused','no_fill') AND shadow_pnl IS NULL"):
        if (r.get("created") or 0) < now - DAY:
            legacy[(r.get("lane"), r.get("rule"),
                    legacy_market_key(r))] = r
    for r in list(legacy.values())[:20]:
        items.append({"variant_id": "legacy:%s:%s" % (r.get("lane"),
                                                      r.get("rule")),
                      "symbol": r.get("symbol"), "state": r.get("state"),
                      "signal_ts": r.get("created"),
                      "why": "legacy pick never shadow-graded"})
    return {"count": len(items) - min(len(legacy), 20) + len(legacy),
            "legacy_ungraded": len(legacy), "items": items[:50],
            "plain": "No grade was invented for any of these."}


def sync_ledger(farm, now=None):
    """Upsert the exact ledger from shadow + legacy records.
    Idempotent: the same records produce the same outcomes."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    rows = _shadow_rows(farm, _registry(farm))
    rows.update(_legacy_rows(farm))
    with farm.lock:
        for r in rows.values():
            r = dict(r, first_seen=now, updated=now)
            farm.db.execute(
                "INSERT INTO learning_outcomes(%s) VALUES(%s) "
                "ON CONFLICT(outcome_key) DO UPDATE SET %s"
                % (",".join(_COLUMNS), ",".join("?" * len(_COLUMNS)),
                   ",".join("%s=excluded.%s" % (c, c) for c in _COLUMNS
                            if c not in ("outcome_key", "first_seen"))),
                [r.get(c) for c in _COLUMNS])
        farm.db.commit()
    saved = _rows(farm, "SELECT source_kind, outcome_kind, state, "
                        "variant_id FROM learning_outcomes")
    counts = {}
    for r in saved:
        k = "%s/%s" % (r["source_kind"], r["outcome_kind"])
        counts[k] = counts.get(k, 0) + 1
    return {"outcomes": len(saved), "counts": counts,
            "closed_shadow_taken": sum(
                1 for r in saved if r["source_kind"] == "shadow"
                and r["outcome_kind"] == "taken"
                and r["state"] == "closed"),
            "variants": sorted({r["variant_id"] for r in saved}),
            "overdue": _overdue(farm, now)}


# -- bounded, replayed adjustments -----------------------------------------

# Code-set dynamic defaults (2026-12-16): learning changed nothing
# on your PC because seven settings had to be typed and no GUI
# fields existed for them. These bars are the program's own --
# 10 earlier independent outcomes fitted, 5 later unseen must
# confirm, bench at -10% of dollars, shrink at -2%, promote at
# +5%, decay bench on the last 8 under -5%. A saved setting still
# overrides its own default; nothing has to be typed.
DEFAULTS = {"min_independent": 10, "min_oos": 5, "bench": -0.10,
            "shrink": -0.02, "promote": 0.05, "decay_window": 8,
            "decay": -0.05}
VARIANT_BAND = "variant:*"


def learning_settings(farm):
    values = dict(DEFAULTS)
    for key, name in SETTING_NAMES.items():
        n = _num(farm.get_setting(name, ""))
        if n is not None:
            values[key] = n
    for key in ("min_independent", "min_oos", "decay_window"):
        values[key] = int(values[key])
    bad = []
    if values["min_independent"] < 10:
        bad.append("minimum independent outcomes is under 10")
    if values["min_oos"] < 5:
        bad.append("minimum out-of-sample outcomes is under 5")
    if values["decay_window"] < 5:
        bad.append("decay window is under 5 outcomes")
    if not values["bench"] < values["shrink"] < 0:
        bad.append("bench/shrink fractions must sit below zero, "
                   "bench under shrink")
    if values["promote"] <= 0:
        bad.append("promote fraction is not above zero")
    if values["decay"] >= 0:
        bad.append("decay fraction is not below zero")
    if bad:
        return None, ("Learning changed nothing: the typed learning "
                      "bars do not hold together (%s)." % "; ".join(bad))
    return values, "Code-set learning bars (saved settings override)."


def _closed_shadow(farm):
    return _rows(farm, "SELECT * FROM learning_outcomes WHERE "
                       "source_kind='shadow' AND outcome_kind='taken' "
                       "AND state='closed' AND pnl_fraction IS NOT NULL "
                       "ORDER BY variant_id, signal_ts, outcome_key")


def _mean(rows):
    return sum(r["pnl_fraction"] for r in rows) / len(rows) if rows else None


def replay_adjustment(kind, rows, size_factor=1.0, extra_edge=0.0):
    """Dollars these exact outcomes would have made under one
    bounded adjustment.  Extra edge keeps only outcomes whose
    recorded edge clears their own base bar plus the extra."""
    unadjusted = sum(r.get("pnl") or 0 for r in rows)
    if kind in ("bench", "decay_bench"):
        adjusted, kept = 0.0, 0
    elif kind == "extra_edge":
        kept_rows = [r for r in rows if r.get("edge") is not None
                     and r.get("base_edge_bar") is not None
                     and r["edge"] > r["base_edge_bar"] + extra_edge]
        adjusted = sum(r.get("pnl") or 0 for r in kept_rows)
        kept = len(kept_rows)
    elif kind == "shrink":
        adjusted, kept = unadjusted * size_factor, len(rows)
    else:
        adjusted, kept = unadjusted, len(rows)
    return {"unadjusted_dollars": round(unadjusted, 6),
            "adjusted_dollars": round(adjusted, 6), "kept": kept,
            "n": len(rows)}


def _candidate(rows, cfg):
    """Fit on the earlier outcomes, judge on the later unseen ones."""
    need = cfg["min_independent"] + cfg["min_oos"]
    if len(rows) < need:
        return None
    train, oos = rows[:-cfg["min_oos"]], rows[-cfg["min_oos"]:]
    mean = _mean(train)
    if mean <= cfg["bench"]:
        kind, factor, extra = "bench", 0.0, 0.0
    elif mean <= cfg["shrink"]:
        kind, factor, extra = "shrink", SHRINK_FACTOR, 0.0
    elif mean < 0 and all(r.get("base_edge_bar") is not None
                          and r.get("edge") is not None for r in rows):
        kind, factor, extra = "extra_edge", 1.0, EXTRA_EDGE
    elif mean < 0:
        kind, factor, extra = "shrink", MILD_SHRINK_FACTOR, 0.0
    elif mean >= cfg["promote"]:
        kind, factor, extra = "promote_candidate", 1.10, 0.0
    else:
        kind, factor, extra = "none", 1.0, 0.0
    replay = replay_adjustment(kind, oos, factor, extra)
    if kind == "none":
        status = "inactive"
    elif kind == "promote_candidate":
        status = "active" if _mean(oos) > 0 else "rejected"
    else:
        status = ("active" if replay["adjusted_dollars"]
                  > replay["unadjusted_dollars"] else "rejected")
    return {"kind": kind, "status": status, "size_factor": factor,
            "extra_edge": extra, "train": train, "oos": oos,
            "train_mean": mean, "oos_mean": _mean(oos),
            "replay": replay}


def _fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True,
                                     default=str).encode()).hexdigest()


def _store(farm, variant, band, cand, cfg, now, reason):
    evidence = {
        "learning_version": LEARNING_VERSION, "settings": cfg,
        "train_keys": [r["outcome_key"] for r in cand["train"]],
        "oos_keys": [r["outcome_key"] for r in cand["oos"]],
        "train_pnl_fractions": [r["pnl_fraction"] for r in cand["train"]],
        "oos_pnl_fractions": [r["pnl_fraction"] for r in cand["oos"]],
        "replay": cand["replay"],
        "split": "chronological; candidate fitted on train only, "
                 "judged on the later unseen outcomes"}
    fp = _fingerprint(variant, band, cand["kind"], cand["status"],
                      evidence)
    old = farm.one("SELECT * FROM learning_adjustments WHERE "
                   "fingerprint=?", (fp,))
    if old:
        return old
    farm.ex("UPDATE learning_adjustments SET status='superseded',"
            "updated=? WHERE variant_id=? AND band_key=? AND "
            "status!='superseded'", (now, variant, band))
    top = farm.one("SELECT MAX(version) v FROM learning_adjustments "
                   "WHERE variant_id=? AND band_key=?", (variant, band))
    farm.ex("INSERT INTO learning_adjustments(fingerprint,variant_id,"
            "band_key,kind,status,version,size_factor,extra_edge,"
            "train_n,oos_n,train_expectancy_fraction,"
            "oos_expectancy_fraction,oos_unadjusted_dollars,"
            "oos_adjusted_dollars,evidence,reason,created,updated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fp, variant, band, cand["kind"], cand["status"],
             (top["v"] or 0) + 1 if top else 1, cand["size_factor"],
             cand["extra_edge"], len(cand["train"]), len(cand["oos"]),
             round(cand["train_mean"], 8), round(cand["oos_mean"], 8),
             cand["replay"]["unadjusted_dollars"],
             cand["replay"]["adjusted_dollars"],
             json.dumps(evidence, default=str), reason, now, now))
    return farm.one("SELECT * FROM learning_adjustments WHERE "
                    "fingerprint=?", (fp,))


def _plain_adjustment(row):
    return {k: row.get(k) for k in
            ("variant_id", "band_key", "kind", "status", "version",
             "size_factor", "extra_edge", "train_n", "oos_n",
             "train_expectancy_fraction", "oos_expectancy_fraction",
             "oos_unadjusted_dollars", "oos_adjusted_dollars", "reason")}


def _decay(farm, rows, cfg, now):
    from .control import proof_verdict
    out = []
    variants = {}
    for r in rows:
        variants.setdefault(r["variant_id"], []).append(r)
    for variant, items in sorted(variants.items()):
        active = farm.one(
            "SELECT * FROM learning_adjustments WHERE variant_id=? "
            "AND band_key=? AND status='active'", (variant, DECAY_BAND))
        if active:
            fresh = _rows(farm, "SELECT id FROM strategy_proof_records "
                                "WHERE variant_id=? AND recorded_ts>?",
                          (variant, active["created"]))
            if fresh and proof_verdict(farm, variant)[0]:
                farm.ex("UPDATE learning_adjustments SET "
                        "status='superseded',updated=? WHERE id=?",
                        (now, active["id"]))
            else:
                out.append(_plain_adjustment(active))
                continue
        window = items[-cfg["decay_window"]:]
        if len(window) < cfg["decay_window"] \
                or _mean(window) > cfg["decay"]:
            continue
        cand = {"kind": "decay_bench", "status": "active",
                "size_factor": 0.0, "extra_edge": 0.0,
                "train": [], "oos": window,
                "train_mean": _mean(window), "oos_mean": _mean(window),
                "replay": replay_adjustment("decay_bench", window)}
        row = _store(
            farm, variant, DECAY_BAND, cand, cfg, now,
            "Decay bench: the last %d independent shadow outcomes "
            "averaged %+.2f%% of dollars after fees, through the "
            "pre-declared %+.2f%% band. It stays benched until a "
            "newer proof record qualifies it; shadow recording "
            "keeps running." % (len(window), 100 * _mean(window),
                                100 * cfg["decay"]))
        out.append(_plain_adjustment(row))
    return out


def learning_cycle(farm, now=None):
    """One local, idempotent learning pass.  See module docstring."""
    now = time.time() if now is None else now
    ledger = sync_ledger(farm, now)
    cfg, why = learning_settings(farm)
    out = {"ran": True, "version": LEARNING_VERSION, "ledger": ledger,
           "settings": {"typed": cfg is not None, "reason": why,
                        "values": cfg, "names": SETTING_NAMES},
           "adjustments": [], "rejected": [], "too_few": [],
           "decay": [], "qualifies_capital": False}
    if cfg is None:
        out["plain"] = ("%s Exact shadow record so far: %d closed "
                        "taken outcome%s." % (
                            why, ledger["closed_shadow_taken"],
                            "" if ledger["closed_shadow_taken"] == 1
                            else "s"))
        return out
    rows = _closed_shadow(farm)
    groups = {}
    for r in rows:
        groups.setdefault((r["variant_id"], r["band_key"]), []).append(r)
        # Exact bands alone are too thin to ever learn on a real
        # PC: the variant as a whole also earns a bounded,
        # unseen-data-checked adjustment, and the exact band
        # refines it when it has the sample.
        groups.setdefault((r["variant_id"], VARIANT_BAND), []).append(r)
    need = cfg["min_independent"] + cfg["min_oos"]
    for (variant, band), items in sorted(groups.items()):
        cand = _candidate(items, cfg)
        if cand is None:
            out["too_few"].append(
                {"variant_id": variant, "band_key": band,
                 "independent_outcomes": len(items), "needed": need,
                 "plain": "Too few independent outcomes (%d of %d): "
                          "no adjustment." % (len(items), need)})
            continue
        reason = (
            "%s for this exact band: %d earlier outcomes averaged "
            "%+.2f%% of dollars after fees; the %d later unseen "
            "outcomes averaged %+.2f%% and replayed $%.2f adjusted "
            "against $%.2f unadjusted, so it is %s. The variant "
            "itself is unchanged and this is not proof."
            % (cand["kind"].replace("_", " "), len(cand["train"]),
               100 * cand["train_mean"], len(cand["oos"]),
               100 * cand["oos_mean"],
               cand["replay"]["adjusted_dollars"],
               cand["replay"]["unadjusted_dollars"], cand["status"]))
        row = _store(farm, variant, band, cand, cfg, now, reason)
        if row["status"] == "active":
            out["adjustments"].append(_plain_adjustment(row))
        elif row["status"] == "rejected":
            out["rejected"].append(_plain_adjustment(row))
    out["decay"] = _decay(farm, rows, cfg, now)
    # Real qualification, not a hard-coded False (v2.4.7): any
    # variant whose active adjustments include a promote and whose
    # own record meets capital_qualification's criteria qualifies.
    try:
        _variants = {r["variant_id"] for r in rows}
        for _v in sorted(_variants):
            _adj = adjustment_for(farm, _v)
            if _adj.get("qualifies_capital"):
                out["qualifies_capital"] = True
                break
    except Exception:
        pass
    try:
        from . import analytics as _analytics
        out["analytics_model"] = _analytics.fit_predictor(farm, now)
    except Exception as exc:  # a fit must never stop trading
        out["analytics_model"] = {"plain": "Analytics fit failed: %s" % exc}
    try:
        out["review"] = record_learning_review(farm, now)
    except Exception as exc:  # a review must never stop trading
        out["review"] = {"plain": "Learning review failed: %s" % exc}
    if not rows:
        out["plain"] = ("Too few independent shadow outcomes (0 "
                        "closed taken): learning changed nothing.")
    elif out["adjustments"] or out["decay"]:
        out["plain"] = ("%d active exact adjustment%s and %d decay "
                        "bench%s, each replayed on unseen outcomes; "
                        "%s."
                        % (len(out["adjustments"]),
                           "" if len(out["adjustments"]) == 1 else "s",
                           len(out["decay"]),
                           "" if len(out["decay"]) == 1 else "es",
                           "at least one variant qualifies capital "
                           "on its own record"
                           if out["qualifies_capital"] else
                           "none of them qualifies capital"))
    else:
        out["plain"] = ("Learning changed nothing: %d closed shadow "
                        "outcome%s, no exact band with %d independent "
                        "outcomes and a tweak that survived unseen "
                        "data." % (len(rows), "" if len(rows) == 1
                                   else "s", need))
    return out


def propose_shadow_variant(farm, base_variant_id, change, evidence,
                           now=None):
    """A strategy idea as a NEW shadow variant proposal.  The base
    variant's registry row is never touched, and a proposal is
    not a running lane until someone builds and registers it."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    fp = _fingerprint(base_variant_id, change)
    proposal_id = "proposal-" + fp[:16]
    proposed = "%s--proposal-%s" % (base_variant_id, fp[:8])
    farm.ex("INSERT OR IGNORE INTO learning_variant_proposals"
            "(proposal_id,base_variant_id,proposed_variant_id,change,"
            "evidence,status,created,updated) VALUES(?,?,?,?,?,?,?,?)",
            (proposal_id, base_variant_id, proposed,
             json.dumps(change, sort_keys=True, default=str),
             json.dumps(evidence, default=str)
             if not isinstance(evidence, str) else evidence,
             "proposed", now, now))
    return farm.one("SELECT * FROM learning_variant_proposals WHERE "
                    "proposal_id=?", (proposal_id,))


# Capital qualification (v2.4.7, audit 2026-12-20 §3A): before
# this, adjustment_for returned qualifies_capital False
# unconditionally, so a promote_candidate could NEVER qualify
# capital by construction. The criteria below are real and are
# computed from the variant's own closed shadow record:
#   * at least QUALIFY_MIN_SETTLED closed taken shadow outcomes
#     -- 30 is the codebase's own "enough trades to call a record
#     proven" count (control.PROVEN_NEGATIVE_MIN_TRADES);
#   * net dollars positive, and the mean pnl fraction at or above
#     the pre-declared promote bar (learning_settings' promote,
#     default +5% of dollars);
#   * a win rate of at least QUALIFY_MIN_WIN_RATE -- a bare
#     majority (50%) plus a margin, chosen because a coin-flip
#     record must not qualify on expectancy arithmetic alone;
#   * an ACTIVE promote_candidate adjustment for the variant, and
#     no bench. This is learning's own qualification signal; the
#     proof gate in control.py still decides registered capital.
QUALIFY_MIN_SETTLED = 30
QUALIFY_MIN_WIN_RATE = 0.55


def capital_qualification(farm, variant_id, promote, bench):
    """(qualifies, numbers) for one variant from its closed
    shadow record. Pure read; no table is written."""
    numbers = {"qualify_min_settled": QUALIFY_MIN_SETTLED,
               "qualify_min_win_rate": QUALIFY_MIN_WIN_RATE}
    if bench or not promote:
        return False, numbers
    cfg, _why = learning_settings(farm)
    promote_bar = (cfg or {}).get("promote", DEFAULTS["promote"])
    numbers["qualify_promote_bar"] = promote_bar
    rows = []
    if _exists(farm, "learning_outcomes"):
        rows = _rows(
            farm, "SELECT pnl, pnl_fraction FROM learning_outcomes "
                  "WHERE variant_id=? AND source_kind='shadow' AND "
                  "outcome_kind='taken' AND state='closed' AND "
                  "pnl_fraction IS NOT NULL",
            (str(variant_id),))
    n = len(rows)
    net = sum(float(r["pnl"] or 0) for r in rows)
    wins = sum(1 for r in rows if (r["pnl"] or 0) > 0)
    win_rate = (wins / n) if n else 0.0
    mean_fraction = (sum(float(r["pnl_fraction"]) for r in rows) / n
                     if n else 0.0)
    numbers.update({"qualify_settled": n, "qualify_net": round(net, 6),
                    "qualify_win_rate": round(win_rate, 6),
                    "qualify_mean_fraction": round(mean_fraction, 6)})
    qualifies = (n >= QUALIFY_MIN_SETTLED and net > 0
                 and mean_fraction >= promote_bar
                 and win_rate >= QUALIFY_MIN_WIN_RATE)
    return qualifies, numbers


def adjustment_for(farm, variant_id, features=None):
    """Bounded learning Risk/the allocator must apply to one
    future candidate.  Extra edges are never stacked (the larger
    of learning and approved Dreaming wins, capped at 5 cents);
    a bench means size zero; a promote-candidate qualifies
    capital only through capital_qualification's real criteria."""
    ensure_schema(farm)
    f = dict(features or {})
    reg = farm.one("SELECT * FROM strategy_registry WHERE "
                   "variant_id=?", (str(variant_id),)) \
        if _exists(farm, "strategy_registry") else None
    lane = f.get("lane") or (reg or {}).get("lane")
    timeframe = f.get("timeframe") or (reg or {}).get("timeframe")
    band = band_key_for(f, lane, timeframe)
    no_edge_band = band_key_for(f, lane, timeframe, exclude=("edge",))
    rows = _rows(farm, "SELECT * FROM learning_adjustments WHERE "
                       "variant_id=? AND status='active' AND "
                       "band_key IN (?,?,?) ORDER BY id",
                 (str(variant_id), band, VARIANT_BAND, DECAY_BAND))
    dreaming = []
    if _exists(farm, "dreaming_approved_exact"):
        dreaming = _rows(
            farm, "SELECT * FROM dreaming_approved_exact WHERE "
                  "variant_id=? AND band_key=? ORDER BY ts DESC, "
                  "fingerprint DESC LIMIT 1",
            (str(variant_id), no_edge_band))
    bench = any(r["kind"] in ("bench", "decay_bench") for r in rows)
    shrinks = [float(r["size_factor"]) for r in rows
               if r.get("size_factor") is not None
               and float(r["size_factor"]) < 1.0]
    factor = 0.0 if bench else (
        min(shrinks) if shrinks else
        max([1.0] + [min(1.10, float(r["size_factor"])) for r in rows
                     if r.get("size_factor") is not None]))
    learned = max([0.0] + [float(r["extra_edge"] or 0) for r in rows])
    dreamed = max([0.0] + [float(r["value"] or 0) for r in dreaming
                           if r.get("parameter") == "extra_edge"])
    extra = min(MAX_EXTRA_EDGE, max(learned, dreamed))
    promote = bool(any(r["kind"] == "promote_candidate" for r in rows)
                   and not bench)
    reasons = [r["reason"] for r in rows if r.get("reason")]
    if dreamed:
        reasons.append("you approved a Dreaming extra edge of "
                       "%.3f for this exact band." % dreamed)
    reason = " ".join(reasons) or (
        "No exact learning adjustment for this band; the proof "
        "gate alone decides capital.")
    qualifies, qualify_numbers = capital_qualification(
        farm, variant_id, promote, bench)
    if qualifies:
        reason = (reason + " This variant's own closed shadow "
                  "record qualifies capital under the stated "
                  "criteria (%d settled, net %+.2f, win rate "
                  "%.0f%%, mean %+.2f%% of dollars)."
                  % (qualify_numbers["qualify_settled"],
                     qualify_numbers["qualify_net"],
                     100 * qualify_numbers["qualify_win_rate"],
                     100 * qualify_numbers["qualify_mean_fraction"]))
    numbers = {"learning_version": LEARNING_VERSION,
               "learning_band": band, "learning_bench": bench,
               "learning_size_factor": factor,
               "learning_extra_edge": extra,
               "learning_promote_candidate": promote,
               "learning_qualifies_capital": qualifies,
               "dreaming_extra_edge": dreamed,
               "learning_reason": reason}
    numbers.update(qualify_numbers)
    return {"variant_id": str(variant_id), "band_key": band,
            "bench": bench, "size_factor": factor,
            "extra_edge": extra, "promote_candidate": promote,
            "qualifies_capital": qualifies, "reason": reason,
            "adjustments": [_plain_adjustment(r) for r in rows],
            "dreaming_approved": dreaming, "numbers": numbers}


# -- all recorded data ----------------------------------------------------
# Joshua's 2026-12-17 correction: learning is NOT only taken/skipped
# trades.  The functions below read every recorded family the program
# saves -- recorder windows and snapshots (including windows never
# picked), books, Bitcoin minute closes, scout markets, coins,
# Polymarket, price gaps, worker/role decisions, trade records,
# gaps/errors and Dreaming -- all strictly before the decision time,
# and turn the relevant evidence into a bounded bar/size change.
# Irrelevant families are counted and shown in the review; they do
# not move a pick they say nothing about.  No lookahead, no hard ban:
# a strong enough real edge can still pass, smaller.

_SOURCE_SQL = (
    ("Kalshi windows", "SELECT COUNT(*) c FROM kalshi_windows WHERE close_ts<?"),
    ("Kalshi prices", "SELECT COUNT(*) c FROM kalshi_snapshots WHERE ts<?"),
    ("Kalshi books", "SELECT COUNT(*) c FROM kalshi_orderbooks WHERE receipt_ts<?"),
    ("Bitcoin minutes", "SELECT COUNT(*) c FROM btc_minute_closes WHERE ts<?"),
    ("longer markets", "SELECT COUNT(*) c FROM scout_snapshots WHERE ts<?"),
    ("coin candles", "SELECT COUNT(*) c FROM spot_candles_tf WHERE ts<?"),
    ("coin books", "SELECT COUNT(*) c FROM spot_orderbooks WHERE ts<?"),
    ("coin scans", "SELECT COUNT(*) c FROM spot_scans WHERE ts<?"),
    ("price-gap scans", "SELECT COUNT(*) c FROM arb_scans WHERE ts<?"),
    ("Polymarket prices", "SELECT COUNT(*) c FROM polymarket_snapshots WHERE ts<?"),
    ("Polymarket books", "SELECT COUNT(*) c FROM polymarket_orderbooks WHERE ts<?"),
    ("worker decisions", "SELECT COUNT(*) c FROM dynamic_roles WHERE ts<?"),
    ("trade records", "SELECT COUNT(*) c FROM trade_records WHERE recorded_ts<?"),
    ("data gaps", "SELECT COUNT(*) c FROM data_gap_ledger WHERE ts<?"),
    ("Dreaming reviews", "SELECT COUNT(*) c FROM dreaming_runs WHERE ts<?"),
    ("graded outcomes", "SELECT COUNT(*) c FROM learning_outcomes WHERE signal_ts<?"),
    ("recorded decisions", "SELECT COUNT(*) c FROM shadow_decisions WHERE ts<?"),
)


def recorded_sources(farm, now):
    """How much of each recorded family existed before ``now``."""
    key = int(now // 60)
    cache = getattr(farm, "_recorded_sources_cache", None)
    if cache and cache[0] == key:
        return dict(cache[1])
    out = {}
    for name, sql in _SOURCE_SQL:
        rows = _rows(farm, sql, (now,))
        out[name] = int(rows[0]["c"]) if rows else 0
    # Snapshot/scan/book families past the records crew's live
    # window sit in verified archives; their counts ride along in
    # records_rollup_counts, so the totals below are the same
    # before and after the rows move.
    try:
        from .records import archived_rows_before
        # Kalshi snapshots are not in this list: learning's own
        # market baseline reads every live one, so the records
        # crew keeps that table live (see records.py).
        for name, table in (("longer markets", "scout_snapshots"),
                            ("Polymarket prices", "polymarket_snapshots"),
                            ("coin books", "spot_orderbooks"),
                            ("coin scans", "spot_scans"),
                            ("price-gap scans", "arb_scans")):
            out[name] = out.get(name, 0) + archived_rows_before(
                farm, table, now)
    except Exception:
        pass
    farm._recorded_sources_cache = (key, dict(out))
    return out


def _settled_window_evidence(farm, c, now):
    """Settled Kalshi windows never mind whether we picked them:
    one snapshot per window near this price and time left."""
    price, left = _num(c.get("price")), _num(c.get("seconds_left"))
    if price is None or not 0 < price < 1:
        return None
    side = "no" if str(c.get("side") or "yes").lower() == "no" else "yes"
    cache = getattr(farm, "_window_evidence_cache", None)
    if cache is None:
        cache = farm._window_evidence_cache = {}
    ckey = (int(now // 300), side, round(price, 2),
            int((left or 0) // 300))
    if ckey in cache:
        return cache[ckey]
    ask, bid = side + "_ask", side + "_bid"
    rows = _rows(
        farm,
        "SELECT w.ticker,w.result,w.close_ts-w.open_ts duration,"
        "s.%s ask,s.%s bid,s.seconds_left "
        "FROM kalshi_snapshots s JOIN kalshi_windows w "
        "ON w.ticker=s.ticker WHERE w.result IN ('yes','no') "
        "AND w.close_ts<? AND s.ts<? AND s.%s BETWEEN ? AND ? "
        "ORDER BY s.ts DESC LIMIT 6000" % (ask, bid, ask),
        (now, now, max(0.01, price - 0.08), min(0.99, price + 0.08)))
    best = {}
    tf = _num(c.get("timeframe_seconds"))
    for r in rows:
        if tf and r.get("duration") and abs(r["duration"] - tf) > 60:
            continue
        if left is not None and r.get("seconds_left") is not None \
                and abs(r["seconds_left"] - left) > 420:
            continue
        old = best.get(r["ticker"])
        score = abs((r.get("seconds_left") or 0) - (left or 0))
        if old is None or score < old[0]:
            best[r["ticker"]] = (score, r)
    items = [r for _s, r in best.values()]
    if not items:
        cache[ckey] = None
        return None
    n = len(items)
    wins = sum(1 for r in items if r["result"] == side)
    avg = sum(r["ask"] for r in items) / n
    fee = sum(0.07 * r["ask"] * (1 - r["ask"]) for r in items) / n
    spreads = [r["ask"] - r["bid"] for r in items
               if r.get("bid") is not None]
    # Shrink toward the market's own price: small samples move little.
    shrunk = (wins + 20.0 * avg) / (n + 20.0)
    out = {"n": n, "wins": wins, "avg_ask": round(avg, 4),
            "fee": round(fee, 4), "shrunk_win": round(shrunk, 4),
            "empirical_edge": round(shrunk - avg - fee, 4),
            "avg_spread": round(sum(spreads) / len(spreads), 4)
            if spreads else None}
    cache[ckey] = out
    return out


def record_evidence(farm, c, now):
    """Actually read the Records Keepers' logs before a pick.

    Finished dirty/missing trade records are first brought up to
    date by their own keeper and indexed by the main keeper
    (append-only; evidence is never overwritten). Then the latest
    similar finished records are read from trade_records payloads
    themselves -- judged data, crew roles, own plan/settings,
    fills/fees/result/errors -- not merely counted. Returns the
    bounded correction and an auditable trail. No record, no claim.
    """
    lane = str(c.get("lane") or "")
    lanes = (("kalshi", "shadow-kalshi") if lane in ("kalshi", "shadow-kalshi")
             else (lane,))
    if not lane or not _exists(farm, "dynamic_picks"):
        return {"factor": 1.0, "extra_edge": 0.0, "notes": [], "trail": None}
    try:
        from .records import TRADE_SCHEMA, sync_trade_record
        with farm.lock:
            if not _exists(farm, "trade_record_index"):
                for _stmt in TRADE_SCHEMA.split(";"):
                    if _stmt.strip(): farm.db.execute(_stmt)
            stale = [r[0] for r in farm.db.execute(
                "SELECT p.id FROM dynamic_picks p "
                "LEFT JOIN trade_record_index i ON i.pick_id=p.id "
                "LEFT JOIN trade_record_dirty d ON d.pick_id=p.id "
                "WHERE p.state='settled' AND p.pnl IS NOT NULL "
                "AND COALESCE(p.outcome_ts,p.created)<=? "
                "AND (d.pick_id IS NOT NULL OR i.pick_id IS NULL "
                "OR i.state IS NOT p.state OR i.pnl IS NOT p.pnl) "
                "ORDER BY COALESCE(p.outcome_ts,p.created) DESC LIMIT 100",
                (now,))]
            was = farm.db.in_transaction
            for pid in stale:
                sync_trade_record(farm.db, pid, now)
            if stale and not was:
                farm.db.commit()
    except Exception:
        pass
    marks = ",".join("?" * len(lanes))
    index = _rows(farm,
        "SELECT * FROM trade_record_index WHERE lane IN (%s) "
        "AND state='settled' AND pnl IS NOT NULL "
        "AND COALESCE(outcome_ts,created)<=? "
        "ORDER BY COALESCE(outcome_ts,created) DESC LIMIT 80" % marks,
        lanes + (now,))
    price = _num(c.get("price")); reviewed = []
    for ix in index:
        entries = _rows(farm, "SELECT seq,kind,ts,summary,payload,hash "
                        "FROM trade_records WHERE pick_id=? ORDER BY seq",
                        (ix["pick_id"],))
        if not entries:
            continue
        by_kind = {}
        for e in entries:
            by_kind.setdefault(e["kind"], []).append(e)
        pick = _json((by_kind.get("pick") or [{}])[-1].get("payload"))
        data = _json((by_kind.get("data") or [{}])[0].get("payload"))
        plan_e = _json((by_kind.get("plan") or [{}])[-1].get("payload"))
        plan = plan_e.get("plan")
        plan = _json(plan) if isinstance(plan, str) else (plan or {})
        old_price = _num(pick.get("price", data.get("price")))
        if lane in ("kalshi", "shadow-kalshi", "polymarket") and price is not None and old_price is not None and abs(old_price - price) > 0.18:
            continue
        numbers = data.get("numbers")
        numbers = _json(numbers) if isinstance(numbers, str) else (numbers or {})
        if c.get("timeframe") and numbers.get("timeframe") and numbers["timeframe"] != c["timeframe"]:
            continue
        reviewed.append({
            "pick_id": ix["pick_id"], "lane": ix["lane"],
            "result_dollars": float(ix["pnl"] or 0),
            "dollars": float(ix["dollars"] or pick.get("dollars") or 0),
            "price": old_price, "outcome_ts": ix.get("outcome_ts"),
            "entries": len(entries), "kinds": sorted(by_kind),
            "crew_decisions": len(by_kind.get("role") or []),
            "fills": len(by_kind.get("fill") or []),
            "fees": float(pick.get("fee") or 0) + float(pick.get("exit_fee") or 0),
            "error": pick.get("terminal_reason"),
            "own_settings": plan.get("own_settings") or {k: plan.get(k) for k in ("dollars", "stop_loss_pct", "profit_pct", "exit_seconds_left")},
            "head_hash": ix.get("head_hash")})
        if len(reviewed) >= 40:
            break
    if not reviewed:
        return {"factor": 1.0, "extra_edge": 0.0, "notes": [],
                "trail": {"records_reviewed": [], "pattern": "No similar finished trade record yet.",
                          "correction": "No record correction invented.",
                          "next_pick_affected": "this pick", "result_since": None}}
    spent = sum(r["dollars"] for r in reviewed)
    ret = sum(r["result_dollars"] for r in reviewed) / spent if spent else 0.0
    wins = sum(r["result_dollars"] > 0 for r in reviewed)
    factor, extra, notes = 1.0, 0.0, []
    if ret < 0:
        weight = len(reviewed) / (len(reviewed) + 3.0)
        factor = max(0.15, 1.0 - 0.70 * weight * min(1.0, -ret + 0.25))
        extra = (0.0025 if lane in ("coins", "price_gaps") else MAX_EXTRA_EDGE) * (0.35 + 0.65 * weight)
        notes.append("Records Keepers: %d similar finished trade record(s) reviewed (%d entries, crew decisions, plans, fills/fees and results); they lost %.0f%% of their money, so this pick is smaller, needs a better price and exits sooner" % (len(reviewed), sum(r["entries"] for r in reviewed), -100 * ret))
    elif ret > 0:
        factor = 1.0 + min(0.5, ret) * len(reviewed) / (len(reviewed) + 20.0)
        notes.append("Records Keepers: %d similar finished trade record(s) reviewed and ahead, so size earns up a little" % len(reviewed))
    trail = {"records_reviewed": reviewed,
             "pattern": "%d similar finished records, %d wins, %.1f%% return on their money" % (len(reviewed), wins, 100 * ret),
             "correction": "size %.0f%%, bar +%.4f, exit sooner if losing" % (100 * factor, extra),
             "next_pick_affected": "this pick's own size, bar and exit",
             "result_since": None}
    return {"factor": round(factor, 4), "extra_edge": round(extra, 6),
            "notes": notes, "trail": trail, "return": round(ret, 4)}


def all_data_adjustment(farm, c, now):
    """Bounded bar/size change from all recorded evidence that
    speaks to this candidate, with the sources and plain reasons."""
    lane = str(c.get("lane") or "")
    price = _num(c.get("price"))
    factor, extra, notes, facts = 1.0, 0.0, [], {}
    binary = lane in ("kalshi", "shadow-kalshi", "polymarket")
    if lane in ("kalshi", "shadow-kalshi"):
        ev = _settled_window_evidence(farm, c, now)
        if ev:
            facts["settled_windows"] = ev
            if ev["n"] >= 20 and ev["empirical_edge"] < 0:
                add = min(0.06, -ev["empirical_edge"]
                          * ev["n"] / (ev["n"] + 50.0) + 0.005)
                extra += add
                notes.append(
                    "%d settled windows at this price and time "
                    "(picked or not) won %d; after fees that price "
                    "band is behind, so the bar rises %.1f cents"
                    % (ev["n"], ev["wins"], 100 * add))
            # Spread is already paid in executable ask/fees/exit
            # check; charging it again as learning was a stack.
        # Our own finished trades at this price, both Kalshi books,
        # every rule: the record Joshua watched lose, not one rule's
        # slice of it.
        if price is not None and 0 < price < 1:
            own = _rows(
                farm, "SELECT symbol,price,dollars,pnl FROM "
                "dynamic_picks WHERE lane IN ('kalshi','shadow-kalshi') "
                "AND state='settled' AND pnl IS NOT NULL AND price "
                "BETWEEN ? AND ? AND created<? "
                "AND (outcome_ts IS NULL OR outcome_ts<=?)",
                (max(0.0, price - 0.12), min(1.0, price + 0.12), now, now))
            own = list({r["symbol"]: r for r in own}.values())
            if own:
                spent = sum(r["dollars"] or 0 for r in own)
                ret = sum(r["pnl"] or 0 for r in own) / spent if spent else 0
                wins = sum(1 for r in own if (r["pnl"] or 0) > 0)
                facts["own_similar"] = {"n": len(own), "wins": wins,
                                        "return": round(ret, 4)}
                if len(own) >= 4 and ret < 0:
                    weight = len(own) / (len(own) + 4.0)
                    add = min(0.09, (0.03 + 0.12 * min(1.0, -ret)) * weight
                              + 0.02)
                    # Settled windows and own trades overlap.
                    extra = max(extra, add)
                    factor = min(factor, max(0.2, 1.0 - 0.75 * weight
                                  * min(1.0, -ret + 0.3)))
                    notes.append(
                        "our %d finished Kalshi trades near this "
                        "price won %d and lost %.0f%% of their money, "
                        "so the bar rises %.1f cents and size falls"
                        % (len(own), wins, -100 * ret, 100 * add))
            same = [r for r in own if r["symbol"] == c.get("symbol")
                    and (r["pnl"] or 0) < 0] if c.get("symbol") else []
            if same:
                facts["same_window_losses"] = len(same)  # counted above once
        # BTC volatility is in the model; no second bar charge.
    elif lane == "coins":
        scans = _rows(farm, "SELECT net FROM arb_scans WHERE ts<? "
                      "ORDER BY ts DESC LIMIT 200", (now,))
        if len(scans) >= 20:
            avg = sum(r["net"] or 0 for r in scans) / len(scans)
            facts["gap_scans"] = {"n": len(scans), "avg_net": round(avg, 4)}
            # Arb gap results are not daily-coin edge units.
        tf = _rows(farm, "SELECT volatility_pct FROM spot_timeframes "
                   "WHERE ts<? ORDER BY ts DESC LIMIT 50", (now,))
        if tf:
            facts["coin_volatility_rows"] = len(tf)
    elif lane == "polymarket":
        graded = _rows(farm, "SELECT outcome,best_ask FROM "
                       "polymarket_shadow WHERE graded_ts IS NOT NULL "
                       "AND graded_ts<=? AND best_ask IS NOT NULL", (now,))
        if len(graded) >= 10:
            facts["polymarket_graded"] = len(graded)
            err = sum((r["best_ask"] or 0) - (r["outcome"] or 0)
                      for r in graded) / len(graded)
            if err > 0.02:
                extra = max(extra, min(0.04, err / 2))
                notes.append("graded Polymarket prices ran hot, "
                             "so the bar rises")
    rec = record_evidence(farm, c, now)
    facts["trade_records_reviewed"] = len((rec.get("trail") or {}).get("records_reviewed") or [])
    facts["learning_trail"] = rec.get("trail")
    factor = min(factor, rec["factor"]) if rec["factor"] < 1 else max(factor, rec["factor"]) if factor >= 1 else factor
    extra = max(extra, rec["extra_edge"])
    notes.extend(rec["notes"])
    gaps = _rows(farm, "SELECT COUNT(*) c FROM data_gap_ledger "
                 "WHERE ts<? AND ts>=?", (now, now - 86400))
    if gaps and gaps[0]["c"]:
        facts["gaps_24h"] = int(gaps[0]["c"])  # incl. own budget: fact, not penalty
    return {"factor": round(max(0.1, min(1.1, factor)), 4),
            "extra_edge": round(min(MAX_EXTRA_EDGE, extra), 6), "notes": notes,
            "facts": facts, "trail": rec.get("trail"),
            "sources": recorded_sources(farm, now)}


def record_learning_review(farm, now=None, force=False):
    """One visible review row: what was read, and the bar/size a
    typical cheap and even Kalshi pick would now face, before/after
    the previous review.  Real rows only; nothing is invented."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    if not force:
        last = _rows(farm, "SELECT ts,plain FROM learning_reviews "
                     "ORDER BY id DESC LIMIT 1")
        if last and now - (last[0]["ts"] or 0) < 600:
            return {"ts": last[0]["ts"], "plain": last[0]["plain"],
                    "throttled": True}
    probes = {}
    for name, price in (("cheap Kalshi (10c)", 0.10),
                        ("even Kalshi (50c)", 0.50)):
        adj = all_data_adjustment(
            farm, {"lane": "kalshi", "side": "yes", "price": price,
                   "seconds_left": 600}, now)
        probes[name] = {"extra_edge": adj["extra_edge"],
                        "size_factor": adj["factor"],
                        "facts": adj["facts"], "notes": adj["notes"]}
    sources = recorded_sources(farm, now)
    old = _rows(farm, "SELECT settings_after FROM learning_reviews "
                "ORDER BY id DESC LIMIT 1")
    before = _json(old[0]["settings_after"]) if old else {}
    plain = "; ".join(
        "%s: bar +%.1f cents, size %.0f%%" % (
            k, 100 * v["extra_edge"], 100 * v["size_factor"])
        for k, v in probes.items())
    notes = [n for v in probes.values() for n in v["notes"]]
    if notes:
        plain += ". " + "; ".join(dict.fromkeys(notes)) + "."
    farm.ex("INSERT INTO learning_reviews(ts,sources,settings_before,"
            "settings_after,plain) VALUES(?,?,?,?,?)",
            (now, json.dumps(sources), json.dumps(before),
             json.dumps(probes), plain))
    return {"ts": now, "sources": sources, "before": before,
            "after": probes, "plain": plain}


def learning_status(farm, now=None):
    """UI-ready per-trade learning: latest pattern, before/after,
    picks judged since, and their finished results. Live learning
    itself is read before every pick, not only in this review."""
    ensure_schema(farm)
    rows = _rows(farm, "SELECT * FROM learning_reviews ORDER BY id DESC LIMIT 1")
    if not rows:
        return {"pattern": None, "before": {}, "after": {},
                "picks_affected": 0, "results_since": {"trades": 0, "pnl": 0.0},
                "plain": "No finished-trade review yet."}
    r = rows[0]
    picks = _rows(farm, "SELECT state,pnl FROM dynamic_picks WHERE created>=?", (r["ts"],))
    done = [x for x in picks if x["state"] == "settled" and x["pnl"] is not None]
    return {"ts": r["ts"], "pattern": r["plain"],
            "before": _json(r["settings_before"]),
            "after": _json(r["settings_after"]),
            "sources": _json(r["sources"]),
            "picks_affected": len(picks),
            "results_since": {"trades": len(done),
                              "wins": sum(x["pnl"] > 0 for x in done),
                              "losses": sum(x["pnl"] < 0 for x in done),
                              "pnl": round(sum(x["pnl"] for x in done), 6)},
            "plain": r["plain"]}


# -- band calibration, accuracy and error diagnosis (2026-12-17) ----------
# Joshua: learning must correct the MODEL, not only raise a bar or
# cut size, and it must report the right data: what the model said,
# what actually happened, where it is overconfident, and what each
# finished trade did wrong.  Everything below reads only outcomes
# that were knowable strictly before the moment it is applied to
# (no lookahead), shrinks hard on small samples toward the model's
# own number, and never invents a record that does not exist.

CALIBRATION_SHRINK = 25.0     # pseudo-outcomes of the model's own say
CALIBRATION_MIN_N = 5         # under this a band changes almost nothing


def prob_band(prob):
    if prob is None:
        return "unrecorded"
    p = max(0.0, min(0.999, float(prob)))
    low = int(p * 10) * 10
    return "%d-%d%%" % (low, low + 10)


def _samples_kalshi(farm, before):
    """Real graded chances for Kalshi, known strictly before
    ``before``, all in Up orientation (prob_up / outcome_up):
    the model's chances replayed over thousands of settled
    real windows and snapshots plus downloaded history (external
    history first -- that is the big sample), our own live picks
    (the small sample that fine-tunes), and the market's own
    snapshot prices (the baseline the model must beat)."""
    out = []
    trading = getattr(farm, "trading", None)
    records = []
    if trading is not None:
        try:
            records = trading.calibration_records(before, True)
        except Exception:
            records = []
    for r in records:
        out.append({"lane": "kalshi", "source": "model",
                    "prob_up": r.get("predicted_up"),
                    "won_up": 1 if r.get("outcome_up") else 0,
                    "ts": r.get("ts"), "bucket": r.get("bucket"),
                    "ticker": r.get("ticker"),
                    "origin": r.get("source")})
    if not records:
        if _exists(farm, "kalshi_history_calibration"):
            for r in _rows(farm, "SELECT ticker,predicted_up,"
                                 "outcome_up,ts,outcome_ts,bucket FROM "
                                 "kalshi_history_calibration WHERE "
                                 "outcome_ts<=? AND ts<?",
                           (before, before)):
                out.append({"lane": "kalshi", "source": "model",
                            "prob_up": r["predicted_up"],
                            "won_up": 1 if r["outcome_up"] else 0,
                            "ts": r["ts"], "bucket": r["bucket"],
                            "ticker": r["ticker"],
                            "origin": "downloaded history"})
        if _exists(farm, "dynamic_picks") and _exists(farm, "kalshi_windows"):
            wins = {r["ticker"]: r["result"] for r in _rows(
                farm, "SELECT ticker,result FROM kalshi_windows WHERE "
                      "result IN ('yes','no')")}
            for r in _rows(farm, "SELECT symbol,side,model_prob,price,"
                                 "created,outcome_ts,numbers FROM "
                                 "dynamic_picks WHERE lane IN "
                                 "('kalshi','shadow-kalshi') AND "
                                 "model_prob IS NOT NULL AND created<? "
                                 "AND outcome_ts IS NOT NULL AND "
                                 "outcome_ts<=?", (before, before)):
                result = wins.get(r["symbol"])
                if result is None:
                    continue
                up = r["model_prob"] if r["side"] == "yes" \
                    else 1 - float(r["model_prob"])
                out.append({"lane": "kalshi", "source": "model",
                            "prob_up": up,
                            "won_up": 1 if result == "yes" else 0,
                            "ts": r["created"], "bucket": None,
                            "ticker": r["symbol"],
                            "origin": "own picks"})
    # Market baseline: one snapshot per settled window, the one
    # closest to 10 minutes left -- what the market itself said.
    if _exists(farm, "kalshi_snapshots") and _exists(farm, "kalshi_windows"):
        cache = getattr(farm, "_market_baseline_cache", None)
        key = int(before // 3600)
        if cache and cache[0] == key:
            out.extend(cache[1])
        else:
            wins = {r["ticker"]: r for r in _rows(
                farm, "SELECT ticker,result,close_ts FROM "
                      "kalshi_windows WHERE result IN ('yes','no') "
                      "AND close_ts<=?", (before,))}
            best = {}
            for r in _rows(farm, "SELECT ticker,yes_ask,ts,"
                                 "seconds_left FROM kalshi_snapshots "
                                 "WHERE yes_ask IS NOT NULL"):
                w = wins.get(r["ticker"])
                if w is None or (r["ts"] or 0) >= (w["close_ts"] or 0):
                    continue
                score = abs((r["seconds_left"] or 0) - 600)
                if r["ticker"] not in best or score < best[r["ticker"]][0]:
                    best[r["ticker"]] = (score, r, w)
            base = [{"lane": "kalshi", "source": "market",
                     "prob_up": r["yes_ask"],
                     "won_up": 1 if w["result"] == "yes" else 0,
                     "ts": r["ts"], "bucket": None,
                     "origin": "market price"}
                    for _s, r, w in best.values()]
            farm._market_baseline_cache = (key, base)
            out.extend(base)
    return out


def _samples_polymarket(farm, before):
    """Graded Polymarket evidence in first-outcome orientation:
    the market's own daily price (baseline) and our model's
    graded signals (model)."""
    out = []
    if not _exists(farm, "polymarket_shadow"):
        return out
    graded = {}
    for r in _rows(farm, "SELECT market_id,outcome,graded_ts,price_0 "
                         "FROM polymarket_shadow WHERE outcome IS "
                         "NOT NULL AND graded_ts IS NOT NULL AND "
                         "graded_ts<=?", (before,)):
        graded[r["market_id"]] = r
        if r["price_0"] is not None:
            out.append({"lane": "polymarket", "source": "market",
                        "prob_up": r["price_0"],
                        "won_up": 1 if r["outcome"] else 0,
                        "ts": r["graded_ts"], "bucket": None,
                        "origin": "market price"})
    if _exists(farm, "polymarket_signals") and graded:
        names = {}
        if _exists(farm, "polymarket_markets"):
            import json as _j
            for r in _rows(farm, "SELECT market_id,outcomes_json FROM "
                                 "polymarket_markets"):
                try:
                    parsed = _j.loads(r["outcomes_json"] or "[]")
                except Exception:
                    parsed = []
                if parsed:
                    names[r["market_id"]] = str(parsed[0])
        for r in _rows(farm, "SELECT market_id,outcome,model_prob,ts "
                             "FROM polymarket_signals WHERE "
                             "model_prob IS NOT NULL AND ts<?",
                       (before,)):
            g = graded.get(r["market_id"])
            if g is None or r["market_id"] not in names:
                continue
            out.append({"lane": "polymarket", "source": "model",
                        "prob_up": r["model_prob"],
                        "won_up": 1 if (str(r["outcome"]) == names[
                            r["market_id"]]) == bool(g["outcome"]) else 0,
                        "ts": r["ts"], "bucket": None,
                        "origin": "own signals"})
    return out


def calibration_samples(farm, before):
    return (_samples_kalshi(farm, before)
            + _samples_polymarket(farm, before))


def _side_view(samples, side):
    """Samples in the orientation of the side being judged."""
    if side == "no":
        return [(1 - float(s["prob_up"]), 1 - int(s["won_up"]))
                for s in samples if s.get("prob_up") is not None]
    return [(float(s["prob_up"]), int(s["won_up"]))
            for s in samples if s.get("prob_up") is not None]


def _band_calibration_own(farm, lane, raw_prob, price=None, side=None,
                          seconds_left=None, before=None):
    """Correct one raw model probability from the graded record in
    its own probability band, strictly before ``before``.

    The big real history is the primary sample (settled windows,
    snapshots and downloaded history replayed by the recorder);
    DUBHUB's own picks fine-tune inside the same pool.  The
    corrected chance is the band's real win rate shrunk toward
    the model's own number by CALIBRATION_SHRINK pseudo-outcomes,
    so a handful of outcomes moves it a little and a real pattern
    (cheap longshots that keep losing) moves it a lot.  The market
    baseline in the same band comes along: a model that cannot
    beat the market's own price there has no edge to claim."""
    raw = _num(raw_prob)
    if raw is None:
        return {"prob": None, "raw": None, "n": 0, "actual": None,
                "market_actual": None, "band": "unrecorded",
                "plain": "No model chance to correct."}
    before = time.time() if before is None else before
    lane_key = "kalshi" if str(lane or "") in (
        "kalshi", "shadow-kalshi") else str(lane or "")
    side = "no" if str(side or "yes").lower() == "no" else "yes"
    # Everything below is in the pick's own side orientation: the
    # band is the band of the chance being judged, and the samples
    # are turned to that side before they are counted.
    band = prob_band(raw)
    samples = [s for s in calibration_samples(farm, before)
               if s["lane"] == lane_key]
    # The correction pool is the pick model's OWN record family:
    # downloaded history chances and live picks.  Snapshot-replay
    # chances belong to the analytics dataset (they fit the
    # prediction model and fill the accuracy report); mixing two
    # model families into one band would calibrate neither.
    own = [s for s in samples if s["source"] == "model"
           and s.get("origin") != "snapshots"]
    if not own:
        own = [s for s in samples if s["source"] == "model"]
    pool = [s for s in own if prob_band(
        (1 - float(s["prob_up"])) if side == "no"
        else float(s["prob_up"])) == band] \
        if all(s.get("prob_up") is not None for s in own) else []
    model = [p for p in _side_view(own, side)
             if prob_band(p[0]) == band]
    scope = "the %s band" % band
    if len(model) < CALIBRATION_MIN_N:
        model = _side_view(own, side)
        pool = own
        scope = "all bands (this band too thin)"
    market = [p for p in _side_view(
        [s for s in samples if s["source"] == "market"], side)
        if prob_band(p[0]) == band]
    n = len(model)
    if not n:
        return {"prob": round(raw, 6), "raw": raw, "n": 0,
                "actual": None,
                "market_actual": (round(sum(w for _p, w in market)
                                         / len(market), 4)
                                  if market else None),
                "band": band, "scope": scope,
                "plain": "No graded record yet for this lane: the "
                         "model's own number stands, uncorrected."}
    actual = sum(w for _p, w in model) / n
    corrected = (n * actual + CALIBRATION_SHRINK * raw) \
        / (n + CALIBRATION_SHRINK)
    corrected = max(0.01, min(0.99, corrected))
    return {"prob": round(corrected, 6), "raw": raw, "n": n,
            "markets": len({s.get("ticker") for s in pool
                            if s.get("ticker")}),
            "actual": round(actual, 4),
            "market_actual": (round(sum(w for _p, w in market)
                                     / len(market), 4)
                              if market else None),
            "band": band, "scope": scope,
            "plain": ("Model said %.0f%% in %s; %d graded chances "
                      "there actually won %.0f%%, so this pick uses "
                      "%.0f%%." % (100 * raw, scope, n, 100 * actual,
                                   100 * corrected))}


def _apply_steering(farm, out, lane_key, side_key, price, before):
    """The history crew's band verdict, applied last so it wins
    over every softer correction (accuracy.band_verdict): where
    the model's calls in this band have run at/below the price
    over a real graded record, the corrected chance is pulled
    TO the price -- the gap is treated as no edge -- until new
    graded chances earn it back.  Where its calls have beaten
    the price, the gap is kept and the record says so.  Thin or
    contested evidence changes nothing.  The verdict and its
    source ride on the pick (``steering``) and its plain line
    leads the pick's own words."""
    if price is None or out.get("prob") is None:
        return out
    try:
        from . import accuracy
        verdict = accuracy.band_verdict(
            farm, lane_key, out.get("band") or "unrecorded",
            side=side_key, price=price, before=before,
            own_record_n=out.get("n"))
    except Exception:
        return out
    if not verdict or verdict.get("verdict") not in (
            "pulled", "trusted"):
        return out
    out = dict(out)
    out["steering"] = verdict
    if verdict["verdict"] == "pulled":
        out["pre_steering_prob"] = out.get("prob")
        out["prob"] = round(max(0.01, min(0.99, float(price))), 6)
        out["plain"] = verdict["plain"] + " " + (out.get("plain")
                                                 or "")
    else:
        out["plain"] = (out.get("plain") or "") + " " \
            + verdict["plain"]
    return out


def _apply_packet_negative(farm, out, lane_key, price):
    """The packet worker's negative-evidence pass (packet_
    learning.py), applied after the lane fit and before
    steering: where the packet cell this price falls in
    measured prices overstating what actually happened, the
    chance is corrected down by the cell's own measured bias;
    where a counter proven on held-out packet record stands
    the cell down, the chance is pulled to the price (the same
    mechanical effect as steering's pulled verdict: the gap is
    no edge).  Positive cells change nothing here -- the
    positive path is packets.packet_correction, untouched.
    The cell is looked up by the side's price, the same
    convention accuracy.band_verdict already uses for packet
    cells.  Every influence is recorded on the pick's own band
    record (out["packet_negative"] / out["packet_counter"])
    with the cell, the measured values and the packet
    version."""
    if price is None or out.get("prob") is None:
        return out
    try:
        from . import packet_learning
        corr = packet_learning.negative_correction(
            farm, lane_key, out["prob"], price)
        counter = packet_learning.active_counter(
            farm, lane_key, price)
    except Exception:
        return out
    if not corr and not counter:
        return out
    out = dict(out)
    if corr:
        out["pre_packet_negative_prob"] = out.get("prob")
        out["prob"] = corr["prob"]
        out["packet_negative"] = corr
        out["plain"] = (out.get("plain") or "") + " " \
            + corr["plain"]
    if counter:
        out["packet_counter"] = counter
        if counter.get("kind") == "stand_down":
            out["pre_stand_down_prob"] = out.get("prob")
            out["prob"] = round(max(0.01, min(0.99,
                                              float(price))), 6)
            out["plain"] = (out.get("plain") or "") \
                + " Packet counter: " + counter["plain"]
    return out


def band_calibration(farm, lane, raw_prob, price=None, side=None,
                     seconds_left=None, before=None):
    """The correction a pick actually uses: the lane's own graded
    record first (``_band_calibration_own``), then the packet fit
    when one was measured on downloaded history and EARNED the
    right to steer -- its held-out score beat both the raw number
    and the market price.  A packet fit that did not improve
    out-of-sample accuracy changes nothing here; its verdict
    stays on file in the accuracy report.  The packet CELLS are
    a separate, signed record: after the fit, the packet
    worker's negative-evidence pass (_apply_packet_negative)
    corrects the chance down by a cell's measured negative
    bias and applies any counter proven on held-out record --
    negative packet evidence is learned from, never gated
    away; positive cells keep exactly the behavior above.
    Packet fits are fitted
    in Yes orientation, so a No-side chance is flipped in, fitted,
    and flipped back; the market anchor is the side's own price
    turned the same way."""
    out = _band_calibration_own(farm, lane, raw_prob, price=price,
                                side=side, seconds_left=seconds_left,
                                before=before)
    if raw_prob is None or out.get("prob") is None:
        return out
    lane_key = "kalshi" if str(lane or "") in (
        "kalshi", "shadow-kalshi") else str(lane or "")
    side_key = "no" if str(side or "yes").lower() == "no" else "yes"
    try:
        from . import packets
        raw_yes = (1.0 - float(raw_prob)) if side_key == "no" \
            else float(raw_prob)
        anchor_yes = None
        if price is not None:
            anchor_yes = (1.0 - float(price)) if side_key == "no" \
                else float(price)
        corr = packets.packet_correction(farm, lane_key, raw_yes,
                                         market_price=anchor_yes)
    except Exception:
        corr = None
    if not corr:
        out = _apply_packet_negative(farm, out, lane_key, price)
        return _apply_steering(farm, out, lane_key, side_key,
                               price, before)
    prob = corr["prob"] if side_key == "yes" else 1.0 - corr["prob"]
    out = dict(out)
    out["own_prob"] = out.get("prob")
    out["prob"] = round(max(0.01, min(0.99, prob)), 6)
    out["packet"] = corr
    out["plain"] = (out.get("plain") or "") + " " + corr["plain"]
    out = _apply_packet_negative(farm, out, lane_key, price)
    return _apply_steering(farm, out, lane_key, side_key,
                           price, before)


def accuracy_report(farm, now=None):
    """Model said X% vs what actually won, by lane, source, price
    band and time-left band -- with the market's own price beside
    the model, the big real history first and DUBHUB's own small
    record named separately, plus an out-of-sample check: the
    earlier half calibrates, the later half is the test."""
    now = time.time() if now is None else now
    samples = calibration_samples(farm, now)
    groups = {}
    for s in samples:
        view = _side_view([s], "yes")
        if not view:
            continue
        prob, won = view[0]
        for kind, key in (("band", prob_band(prob)),
                          ("time", s.get("bucket") or "unrecorded")):
            g = groups.setdefault((s["lane"], s["source"], kind, key),
                                  {"n": 0, "said": 0.0, "won": 0})
            g["n"] += 1
            g["said"] += prob
            g["won"] += won
    rows = []
    for (lane, source, kind, key), g in sorted(groups.items()):
        if not g["n"]:
            continue
        said = g["said"] / g["n"]
        actual = g["won"] / g["n"]
        rows.append({"lane": lane, "source": source, "kind": kind,
                     "key": key, "n": g["n"],
                     "said": round(said, 4), "actual": round(actual, 4),
                     "error": round(said - actual, 4)})
    lines, over, accurate, thin = [], [], [], []
    for r in rows:
        if r["source"] != "model" or r["kind"] != "band":
            continue
        label = "%s %s: said %.0f%%, won %.0f%% (%d chances)" % (
            r["lane"].title(), r["key"], 100 * r["said"],
            100 * r["actual"], r["n"])
        if r["n"] < 20:
            thin.append(label + " -- too few to trust yet")
        elif r["error"] >= 0.07:
            over.append(label + " -- overconfident")
        elif abs(r["error"]) <= 0.03:
            accurate.append(label + " -- about right")
        else:
            lines.append(label)
    plain = []
    totals = {}
    # Per-platform only (Joshua, 2026-12-17): every platform's
    # data, model and accuracy are its own.  No blended totals
    # across platforms, ever -- Kalshi numbers never describe
    # Polymarket and neither describes coins.
    for lane in ("kalshi", "polymarket", "coins"):
        origins = {}
        total_market = 0
        for s in samples:
            if s["lane"] != lane:
                continue
            if s["source"] == "model":
                origins[s.get("origin") or "model"] = \
                    origins.get(s.get("origin") or "model", 0) + 1
            else:
                total_market += 1
        total_model = sum(origins.values())
        totals[lane] = {"model": total_model, "market": total_market,
                        "origins": dict(origins)}
        if total_model or total_market:
            plain.append(
                "%s: learned from %s graded real chances of its "
                "own -- %s model chances (%s) and %s of its own "
                "market prices."
                % (lane.title(), format(total_model + total_market, ","),
                   format(total_model, ","),
                   ", ".join("%s %s" % (format(v, ","), k)
                             for k, v in sorted(origins.items())),
                   format(total_market, ",")))
    if over:
        plain.append("Overconfident: " + "; ".join(over[:3]) + ".")
    if accurate:
        plain.append("About right: " + "; ".join(accurate[:2]) + ".")
    if thin:
        plain.append("Too few to judge: " + "; ".join(thin[:3]) + ".")
    if lines:
        plain.append("In between: " + "; ".join(lines[:2]) + ".")
    market = [r for r in rows if r["source"] == "market"
              and r["kind"] == "band" and r["n"] >= 20]
    for lane in ("kalshi", "polymarket"):
        lane_market = [r for r in market if r["lane"] == lane]
        if lane_market:
            worst = max(lane_market, key=lambda r: abs(r["error"]))
            plain.append("%s market's own price, %s: said %.0f%%, "
                         "won %.0f%% (%d) -- its model has to beat "
                         "that, not just itself."
                         % (lane.title(), worst["key"],
                            100 * worst["said"], 100 * worst["actual"],
                            worst["n"]))
    # Out-of-sample, per platform: earlier half builds the band
    # corrections, later half is judged raw vs corrected.  No
    # lookahead, and platforms are never pooled into one test.
    oos = {}
    for lane in ("kalshi", "polymarket"):
        model_samples = sorted(
            (s for s in samples if s["source"] == "model"
             and s["lane"] == lane and s.get("ts") is not None
             and s.get("prob_up") is not None),
            key=lambda s: s["ts"])
        if len(model_samples) < 40:
            if model_samples:
                plain.append("%s: only %d graded model chances -- "
                             "too few for an out-of-sample test yet."
                             % (lane.title(), len(model_samples)))
            continue
        half = len(model_samples) // 2
        train, test = model_samples[:half], model_samples[half:]
        by_band = {}
        for s in train:
            p, w = _side_view([s], "yes")[0]
            by_band.setdefault(prob_band(p), []).append(w)
        raw_err = cor_err = 0.0
        for s in test:
            p, w = _side_view([s], "yes")[0]
            band_wins = by_band.get(prob_band(p)) or []
            if band_wins:
                actual = sum(band_wins) / len(band_wins)
                cor = (len(band_wins) * actual
                       + CALIBRATION_SHRINK * p) \
                    / (len(band_wins) + CALIBRATION_SHRINK)
            else:
                cor = p
            raw_err += abs(p - w)
            cor_err += abs(cor - w)
        oos[lane] = {"train_n": len(train), "test_n": len(test),
                     "raw_error": round(raw_err / len(test), 4),
                     "corrected_error": round(cor_err / len(test), 4)}
        plain.append(
            "%s out-of-sample test (earlier %d chances calibrate, "
            "later %d are the test): raw model misses by %.0f "
            "points on average, band-corrected by %.0f points."
            % (lane.title(), len(train), len(test),
               100 * oos[lane]["raw_error"],
               100 * oos[lane]["corrected_error"]))
    # Packet fits: what the downloaded history measured, per
    # platform, with the before/after numbers on the record.  A
    # fit that did not beat the market price out-of-sample says
    # so and steers nothing.
    packet_info = {}
    try:
        from . import packets
        packet_info = packets.packets_summary(farm, now)
        for lane in ("kalshi", "polymarket"):
            fit = (packet_info.get("lanes") or {}).get(lane, {}) \
                .get("fit")
            if not fit:
                continue
            if fit["steers"]:
                plain.append(
                    "%s packet fit (%s) steers: held-out Brier raw "
                    "%.3f, market %.3f, corrected %.3f over %s "
                    "chances it never saw in fitting."
                    % (lane.title(), fit["method"],
                       fit["brier_raw"] or 0, fit["brier_market"] or 0,
                       fit["brier_cal"] or 0,
                       format(fit["test_n"] or 0, ",")))
            else:
                plain.append(
                    "%s packet fit measured and does NOT steer: "
                    "held-out Brier raw %.3f, market %.3f, "
                    "corrected %.3f -- no proven improvement, so "
                    "picks keep the existing number."
                    % (lane.title(), fit["brier_raw"] or 0,
                       fit["brier_market"] or 0,
                       fit["brier_cal"] or 0))
    except Exception:
        packet_info = {}
    if not plain:
        plain.append("No graded chances yet: accuracy is unproven, "
                     "and the screen says so instead of guessing.")
    return {"rows": rows, "plain_lines": plain, "oos": oos,
            "totals": totals, "packets": packet_info,
            "overconfident": over, "accurate": accurate, "thin": thin}


# -- per-trade error diagnosis ---------------------------------------------

def diagnose_trade(farm, row):
    """One finished trade -> the plain causes its own record
    actually supports.  Nothing is named that the record cannot
    back up; a thin record says so."""
    if not row or row.get("state") != "settled" \
            or row.get("pnl") is None:
        return []
    pnl = float(row["pnl"])
    fees = float(row.get("fee") or 0) + float(row.get("exit_fee") or 0)
    n = _json(row.get("numbers"))
    causes = []
    have = [row.get("model_prob") is not None, bool(n),
            row.get("terminal_reason")]
    if sum(bool(x) for x in have) < 2:
        return ["not enough record to say"]
    prob, price = _num(row.get("model_prob")), _num(row.get("price"))
    reason = str(row.get("terminal_reason") or "")
    shadow = str(row.get("shadow_result") or "")
    if pnl < 0 and fees and pnl + fees > 0:
        causes.append("fees ate it")
    if pnl < 0 and prob is not None and price is not None \
            and prob - price >= 0.15:
        causes.append("model overconfident at this price")
    left = _num(n.get("seconds_left"))
    if pnl < 0 and left is not None and left < 120:
        causes.append("entered very late")
    if "sold_by_plan" in reason or "stop" in reason.lower():
        if shadow.startswith("would have won"):
            causes.append("sold too early -- it went on to win")
        elif pnl < 0:
            causes.append("stop sold it at a loss")
    if reason == "settled" and pnl < 0:
        causes.append("wrong direction -- held to the end and lost")
    if reason == "settled" and pnl > 0:
        causes.append("right call, held to the end")
    if not causes:
        causes.append("market moved against it" if pnl < 0
                      else "won, no single cause stands out")
    return causes


def diagnosis_counts(farm, now=None):
    """Counts by diagnosed cause across every finished trade, so
    the pattern is one glance, not a story per trade."""
    now = time.time() if now is None else now
    counts, total = {}, 0
    if _exists(farm, "dynamic_picks"):
        for r in _rows(farm, "SELECT * FROM dynamic_picks WHERE "
                             "state='settled' AND pnl IS NOT NULL "
                             "AND created<=?", (now,)):
            total += 1
            for cause in diagnose_trade(farm, r):
                counts[cause] = counts.get(cause, 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])
    lines = ["%s: %d of %d finished trades" % (cause, n, total)
             for cause, n in top[:4]]
    return {"total": total, "counts": dict(top), "lines": lines}


# -- the brain as a library + the variables inventory ---------------
# Joshua, 2026-12-17: the learning memory is a managed library --
# scoped per platform, versioned by the review that wrote it, with
# attribution -- and a Librarian crew (under Records) keeps it:
# indexing, exact-duplicate checks, stale flags, and compaction
# summaries that never delete evidence.  The inventory below is
# the have-vs-missing audit of every variable learning needs,
# counted from the real record, never assumed.

def _inv_entry(variable, rows, since, note=""):
    rows = int(rows or 0)
    status = ("recorded" if rows >= 100 else
              "partial" if rows > 0 else "not recorded")
    return {"variable": variable, "rows": rows,
            "since": since, "status": status, "note": note}


def data_inventory(farm, now=None):
    """Have-vs-missing for the variables learning reads, per lane,
    counted from what is actually stored today.  Cached on the
    farm for a minute: screens refresh often and must stay cheap."""
    now = time.time() if now is None else now
    cache = getattr(farm, "_inventory_cache", None)
    if cache and now - cache[0] < 60:
        return cache[1]
    out = _data_inventory(farm, now)
    try:
        farm._inventory_cache = (now, out)
    except Exception:
        pass
    return out


def _data_inventory(farm, now):
    lanes = {}
    # Kalshi: analytics feature rows carry the computed variables.
    feat_counts, feat_rows, feat_since = {}, 0, None
    if _exists(farm, "analytics_features"):
        for r in _rows(farm, "SELECT ts,features FROM "
                             "analytics_features WHERE lane='kalshi' "
                             "ORDER BY id DESC LIMIT 5000"):
            feat_rows += 1
            feat_since = r["ts"] if feat_since is None else min(
                feat_since, r["ts"] or feat_since)
            for k, v in _json(r["features"]).items():
                if v is not None:
                    feat_counts[k] = feat_counts.get(k, 0) + 1
    kalshi = [
        _inv_entry("volatility 15m / 1h / 4h lookbacks",
                   feat_counts.get("volatility"), feat_since),
        _inv_entry("distance to target (%)", feat_counts.get(
            "distance_pct"), feat_since),
        _inv_entry("distance in volatility units", feat_counts.get(
            "distance_vol_units"), feat_since),
        _inv_entry("momentum 5m / 15m", max(
            feat_counts.get("momentum_5m_pct") or 0,
            feat_counts.get("momentum_15m_pct") or 0), feat_since),
        _inv_entry("book depth (contracts)", feat_counts.get(
            "book_depth_contracts"), feat_since),
        _inv_entry("book imbalance", feat_counts.get(
            "book_imbalance"), feat_since,
            "only on rows where a full book was fetched"),
        _inv_entry("fee per contract", feat_counts.get(
            "fee_per_contract"), feat_since,
            "also on every pick's own record"),
        _inv_entry("recent average spot (settlement window)",
                   feat_counts.get("recent_average_spot"), feat_since),
        _inv_entry("candle range 15m", feat_counts.get(
            "candle_range_15m_pct"), feat_since,
            "recording starts with the next checks"),
        _inv_entry("hour of day (context)", feat_counts.get(
            "hour_local"), feat_since,
            "recording starts with the next checks"),
        _inv_entry("time left in window", feat_counts.get(
            "seconds_left"), feat_since),
    ]
    if _exists(farm, "kalshi_snapshots"):
        n = _one_count(farm, "SELECT COUNT(*) c FROM kalshi_snapshots")
        kalshi.append(_inv_entry("bid/ask spread (snapshots)", n, None))
    if _exists(farm, "kalshi_windows"):
        n = _one_count(farm, "SELECT COUNT(*) c FROM kalshi_windows "
                             "WHERE result IS NOT NULL")
        kalshi.append(_inv_entry("settlement outcome (windows)", n, None))
    lanes["kalshi"] = kalshi
    # Polymarket: variables live on each pick's recorded signal.
    sig_counts, sig_rows, sig_since = {}, 0, None
    if _exists(farm, "dynamic_picks"):
        # Bounded: the newest 2,000 Polymarket pick records carry
        # the signal variables; the row total comes from SQL.
        sig_rows = _one_count(farm, "SELECT COUNT(*) c FROM "
                                    "dynamic_picks WHERE "
                                    "lane='polymarket'")
        for r in _rows(farm, "SELECT created,numbers FROM "
                             "dynamic_picks WHERE lane='polymarket' "
                             "ORDER BY id DESC LIMIT 2000"):
            sig_since = r["created"] if sig_since is None else min(
                sig_since, r["created"] or sig_since)
            sig = _json(r["numbers"]).get("signal") or {}
            for k, v in sig.items():
                if v is not None:
                    sig_counts[k] = sig_counts.get(k, 0) + 1
    lanes["polymarket"] = [
        _inv_entry("spot / strike / distance", sig_counts.get("spot"),
                   sig_since),
        _inv_entry("volatility (daily)", sig_counts.get("vol_daily"),
                   sig_since),
        _inv_entry("book ask / spread", max(
            sig_counts.get("book_ask") or 0,
            sig_counts.get("book_spread") or 0), sig_since),
        _inv_entry("book depth", sig_counts.get("depth"), sig_since),
        _inv_entry("days left", sig_counts.get("days"), sig_since),
        _inv_entry("a features table like Kalshi's", 0, None,
                   "not recorded -- variables live on pick records only"),
    ]
    # Coins: variables live on pick/campaign records and candles.
    coin_rows = coin_since = 0
    if _exists(farm, "dynamic_picks"):
        row = _rows(farm, "SELECT COUNT(*) c, MIN(created) mn FROM "
                          "dynamic_picks WHERE lane='coins'")
        if row:
            coin_rows = int(row[0]["c"] or 0)
            coin_since = row[0]["mn"]
    candles = 0
    for table in ("spot_candles", "coin_candles", "btc_minutes"):
        if _exists(farm, table):
            candles += _one_count(
                farm, "SELECT COUNT(*) c FROM %s" % table)
    lanes["coins"] = [
        _inv_entry("pick/campaign records with their numbers",
                   coin_rows, coin_since),
        _inv_entry("price candles/minutes stored", candles, None),
        _inv_entry("a features table like Kalshi's", 0, None,
                   "not recorded -- variables live on pick records only"),
    ]
    # Outcomes and costs are shared record-keeping, per pick.
    settled = fees = 0
    if _exists(farm, "dynamic_picks"):
        settled = _one_count(farm, "SELECT COUNT(*) c FROM "
                                   "dynamic_picks WHERE state='settled'")
        fees = _one_count(farm, "SELECT COUNT(*) c FROM dynamic_picks "
                                "WHERE COALESCE(fee,0)>0")
    lanes["all lanes"] = [
        _inv_entry("settlement / exit reason / hold time", settled, None,
                   "on every finished pick's record"),
        _inv_entry("fees actually charged", fees, None,
                   "on every filled pick's record"),
    ]
    lines = []
    for lane, entries in lanes.items():
        for e in entries:
            lines.append("%s · %s — %s (%s rows)" % (
                lane.title(), e["variable"], e["status"], e["rows"]))
    return {"lanes": lanes, "lines": lines}


def _one_count(farm, sql, args=()):
    rows = _rows(farm, sql, args)
    return int(rows[0]["c"] or 0) if rows else 0


def library_view(farm, now=None):
    """The brain's contents as a library: per-platform sections of
    patterns (from the newest review, attributed and versioned by
    it), accuracy verdicts on file, and the reference packets --
    the downloaded history the fits read.  Kalshi entries never
    feed Polymarket; sections are per platform by construction."""
    now = time.time() if now is None else now
    sections, packets = [], []
    review = None
    if _exists(farm, "learning_reviews"):
        rows = _rows(farm, "SELECT * FROM learning_reviews "
                           "ORDER BY id DESC LIMIT 1")
        if rows:
            review = (rows[0]["ts"], _json(rows[0].get("settings_after")),
                      rows[0].get("plain") or "")
    if review:
        ts, probes, plain = review
        for name, v in (probes or {}).items():
            low = str(name).lower()
            lane = ("kalshi" if "kalshi" in low else
                    "polymarket" if "polymarket" in low else
                    "coins" if "coin" in low else "shared")
            notes = "; ".join(v.get("notes") or [])
            sections.append({
                "lane": lane, "kind": "pattern", "name": str(name),
                "detail": ("bar +%.1f cents, size %.0f%%. %s" % (
                    100 * float(v.get("extra_edge") or 0),
                    100 * float(v.get("size_factor") or 0),
                    notes))[:240],
                "version_ts": ts,
                "attribution": "learning review of %s" % time.strftime(
                    "%b %d %I:%M %p", time.localtime(ts))})
    def _packet(lane, label, table, ts_col="ts", where=""):
        if not _exists(farm, table):
            return
        rows = _rows(farm, "SELECT COUNT(*) c, MIN(%s) mn, MAX(%s) mx "
                           "FROM %s %s" % (ts_col, ts_col, table, where))
        if rows and rows[0]["c"]:
            packets.append({"lane": lane, "name": label,
                            "rows": int(rows[0]["c"] or 0),
                            "from_ts": rows[0]["mn"],
                            "to_ts": rows[0]["mx"]})
    _packet("kalshi", "Settled Kalshi windows (prices + outcomes)",
            "kalshi_windows", "close_ts", "WHERE result IS NOT NULL")
    _packet("kalshi", "Kalshi price snapshots", "kalshi_snapshots")
    _packet("kalshi", "Kalshi books saved", "kalshi_orderbooks")
    _packet("polymarket", "Polymarket markets recorded on picks",
            "dynamic_picks", "created", "WHERE lane='polymarket'")
    _packet("coins", "Coin pick/campaign records", "dynamic_picks",
            "created", "WHERE lane='coins'")
    _packet("kalshi", "Packet base rates (downloaded history: "
            "Becker archive, Kalshi settled markets, KXBTC15M "
            "settlements)", "base_rates", "imported_ts",
            "WHERE lane='kalshi'")
    _packet("polymarket", "Packet base rates (downloaded history: "
            "Polymarket resolved-market corpus, Becker archive)",
            "base_rates", "imported_ts", "WHERE lane='polymarket'")
    try:
        from . import packets as _packets
        coin_ref = _packets.coin_reference(farm)
        if coin_ref:
            packets.append({"lane": "coins",
                            "name": "Packet reference (spot history: "
                                    "volatility regimes)",
                            "rows": int(coin_ref.get("months") or 0),
                            "from_ts": coin_ref.get("from_ts"),
                            "to_ts": coin_ref.get("to_ts")})
    except Exception:
        pass
    return {"sections": sections, "packets": packets,
            "entries": len(sections),
            "review_ts": review[0] if review else None}


def run_librarian(farm, now=None, force=False):
    """One real Librarian pass over the brain library: index the
    entries per platform, find exact-duplicate patterns, flag
    stale ones, and write a compaction summary (counts of the raw
    record -- evidence itself is never deleted).  The pass is
    logged as a hive job with its crew, like every other job.
    Its trigger is the history crew's pass, which is itself
    event-driven (events.py); the 10-minute throttle below is
    the backstop for passes the crew runs on its own cadence,
    and an evidence-triggered pass forces past it -- a burst of
    finished trades is exactly when the library has new work,
    and finishing never runs this pass itself."""
    now = time.time() if now is None else now
    if not force and _exists(farm, "brain_library_log"):
        last = _rows(farm, "SELECT MAX(ts) mx FROM brain_library_log")
        if last and last[0]["mx"] and now - last[0]["mx"] < 600:
            return {"ts": last[0]["mx"], "throttled": True,
                    "plain": "Librarian pass already ran recently."}
    lib = library_view(farm, now)
    inv = data_inventory(farm, now)
    names = [s["name"] for s in lib["sections"]]
    dupes = sorted({n for n in names if names.count(n) > 1})
    stale = [s["name"] for s in lib["sections"]
             if s.get("version_ts") and now - s["version_ts"] > 48 * 3600]
    per_lane = {}
    for s in lib["sections"]:
        per_lane[s["lane"]] = per_lane.get(s["lane"], 0) + 1
    raw_rows = sum(p["rows"] for p in lib["packets"])
    report = {"ts": now, "entries": lib["entries"],
              "per_lane": per_lane, "duplicates": dupes,
              "stale": stale, "packets": lib["packets"],
              "raw_rows_indexed": raw_rows,
              "missing": [l for l in inv["lines"]
                          if "not recorded" in l][:8],
              "plain": ("Library: %d pattern entries (%s). %s. %s. "
                        "Reference packets hold %s raw rows; nothing "
                        "was deleted." % (
                            lib["entries"],
                            ", ".join("%s %d" % kv for kv in
                                      sorted(per_lane.items())) or "none",
                            ("exact duplicates: " + ", ".join(dupes))
                            if dupes else "no exact duplicates",
                            ("stale (over 48h): " + ", ".join(stale))
                            if stale else "nothing stale",
                            format(raw_rows, ",")))}
    try:
        farm.ex("CREATE TABLE IF NOT EXISTS brain_library_log"
                "(ts REAL, payload TEXT)")
        farm.ex("INSERT INTO brain_library_log(ts,payload) "
                "VALUES(?,?)", (now, json.dumps(report)))
    except Exception:
        pass
    if _exists(farm, "hive_jobs"):
        try:
            cur = farm.db.execute(
                "INSERT INTO hive_jobs(lead,job,state,started,finished,"
                "items,accepted,copies,reason) VALUES('librarian',"
                "'librarian-pass','done',?,?,?,1,1,?)",
                (now, now, lib["entries"], report["plain"][:200]))
            job_id = cur.lastrowid
            farm.db.commit()
            for role, state in (("intake", "done"), ("index", "done"),
                                ("dedupe", "done"), ("stale-check", "done"),
                                ("compact", "done")):
                farm.db.execute(
                    "INSERT INTO hive_workers(job_id,lead,role,"
                    "copy_index,state) VALUES(?, 'librarian', ?, 1, ?)",
                    (job_id, role, state))
            farm.db.commit()
        except Exception:
            pass
    return report
