"""The analytics layer (2026-12-17).

Joshua asked who analyzes the market, who runs the algorithms
that give the workers their data.  Honest answer before this
module: gathering existed (paced clients and the recorder save
prices, books, candles and history), but "Analyst/Fair Value"
was one distance + volatility + time formula, then shrunk
toward the market price because the record already showed the
market out-forecasts it.  There was no analytics engine and no
fitted prediction algorithm.

This module is that layer, named honestly:

* GATHERING is the recorder/paced clients (not here).
* ANALYTICS (here): market features computed from the big real
  recorded data -- volatility regimes at several lookbacks,
  distance-to-target in volatility units, momentum, book
  imbalance/spread/depth, fee pressure, and base rates by
  price/time band from settled history.  Features are recorded
  to ``analytics_features`` so a pick's numbers can show exactly
  what the workers were given.
* PREDICTION (here): a base-rate model over (distance band x
  time-left band) fitted and validated WALK-FORWARD on
  thousands of real settled windows -- earlier windows fit,
  later windows test, no lookahead.  It is scored out-of-sample
  against the market's own price.  Where it does not beat the
  market price, ``beats_market`` is False and pick logic must
  say so and lean on the market price instead.  The fitted
  result is recorded in ``prediction_models``; nothing here is
  dressed up as an edge the out-of-sample record does not show.

Local DB only.  No provider request is made by this module.
"""
import json
import math
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS analytics_features(
 id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, lane TEXT,
 features TEXT);
CREATE INDEX IF NOT EXISTS analytics_features_ticker
 ON analytics_features(ticker, ts);
CREATE TABLE IF NOT EXISTS prediction_models(
 id INTEGER PRIMARY KEY, fitted_ts REAL, lane TEXT,
 train_n INTEGER, test_n INTEGER, model_brier REAL,
 market_brier REAL, model_mae REAL, market_mae REAL,
 beats_market INTEGER, table_json TEXT, plain TEXT);
"""

TIME_BUCKETS = ((120, "<2m"), (300, "2-5m"), (600, "5-10m"),
                (900, "10-15m"))
DIST_EDGES = (-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0)
SHRINK = 15.0


def ensure_schema(farm):
    with farm.lock:
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _num(v):
    try:
        out = float(v)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def time_bucket(seconds_left):
    if seconds_left is None:
        return "unrecorded"
    for limit, label in TIME_BUCKETS:
        if seconds_left <= limit:
            return label
    return ">15m"


def dist_bucket(dist_vol):
    if dist_vol is None:
        return "unrecorded"
    edges = DIST_EDGES
    for i, edge in enumerate(edges):
        if dist_vol < edge:
            low = edges[i - 1] if i else None
            return "%s..%s" % (low if low is not None else "-inf", edge)
    return "%s..inf" % edges[-1]


def _minute_series(farm, before):
    rows = _rows(farm, "SELECT ts,close FROM btc_minute_closes "
                       "WHERE ts<=? ORDER BY ts", (before,))
    return [(r["ts"], r["close"]) for r in rows
            if r["close"]]


def _vol_at(series, ts, lookback_seconds):
    """Realized volatility (per sqrt-second) from the minute
    closes in the lookback ending at ``ts``; None when the
    recorded minutes do not cover it."""
    closes = [c for t, c in series if ts - lookback_seconds <= t <= ts]
    if len(closes) < 5:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(rets) < 4:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var) / math.sqrt(60.0)


def _spot_at(series, ts):
    best = None
    for t, c in series:
        if t <= ts:
            best = c
        else:
            break
    return best


def window_dataset(farm, before):
    """One feature row per settled window per time-left bucket,
    from recorded snapshots and minute closes only.  The spot is
    the snapshot's own cross-venue stand-in; the market chance is
    its Yes ask; the outcome is the window's real result."""
    windows = {r["ticker"]: r for r in _rows(
        farm, "SELECT ticker,target,close_ts,result FROM "
              "kalshi_windows WHERE result IN ('yes','no') "
              "AND close_ts<=? AND target IS NOT NULL", (before,))}
    if not windows:
        return []
    series = _minute_series(farm, before)
    snaps = _rows(farm, "SELECT ticker,ts,standin,yes_ask,"
                        "seconds_left FROM kalshi_snapshots WHERE "
                        "standin IS NOT NULL AND yes_ask IS NOT NULL")
    best = {}
    for s in snaps:
        w = windows.get(s["ticker"])
        if w is None or (s["ts"] or 0) >= (w["close_ts"] or 0):
            continue
        bucket = time_bucket(s["seconds_left"])
        if bucket in ("unrecorded", ">15m"):
            continue
        center = {"<2m": 60, "2-5m": 210, "5-10m": 450,
                  "10-15m": 750}[bucket]
        score = abs((s["seconds_left"] or 0) - center)
        key = (s["ticker"], bucket)
        if key not in best or score < best[key][0]:
            best[key] = (score, s, w, bucket)
    out = []
    vol_cache = {}
    for _score, s, w, bucket in best.values():
        ts = s["ts"]
        hour = int(ts // 3600)
        if hour not in vol_cache:
            vol_cache[hour] = _vol_at(series, ts, 3600)
        vol = vol_cache[hour]
        spot, target = s["standin"], w["target"]
        if not spot or not target or not vol:
            continue
        left = max(1.0, float(s["seconds_left"] or 1))
        dist_vol = ((spot - target) / target) / (vol * math.sqrt(left))
        closes = [c for t, c in series if ts - 900 <= t <= ts]
        momentum = ((closes[-1] / closes[0] - 1.0)
                    if len(closes) >= 5 else None)
        out.append({"ticker": s["ticker"], "ts": ts,
                    "close_ts": w["close_ts"], "bucket": bucket,
                    "dist_vol": round(dist_vol, 4),
                    "dist_bucket": dist_bucket(dist_vol),
                    "momentum": momentum, "vol_1h": vol,
                    "market_prob": s["yes_ask"],
                    "outcome_up": 1 if w["result"] == "yes" else 0})
    return sorted(out, key=lambda r: (r["close_ts"], r["ts"]))


def _predict_from_table(table, row):
    cell = table.get("%s|%s" % (row["dist_bucket"], row["bucket"]))
    if not cell or not cell.get("n"):
        return row["market_prob"]
    n, rate = cell["n"], cell["rate"]
    return (n * rate + SHRINK * row["market_prob"]) / (n + SHRINK)


def fit_predictor(farm, now=None, force=False):
    """Walk-forward fit + out-of-sample score, recorded.  Earlier
    windows fit the base-rate table; later windows are the test.
    Throttled to one fit per 30 minutes unless forced."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    last = _rows(farm, "SELECT * FROM prediction_models ORDER BY "
                       "id DESC LIMIT 1")
    if last and not force and now - (last[0]["fitted_ts"] or 0) < 1800:
        return _model_plain(last[0])
    data = window_dataset(farm, now)
    tickers = sorted({r["ticker"] for r in data},
                     key=lambda t: min(r["close_ts"] for r in data
                                       if r["ticker"] == t))
    if len(tickers) < 40:
        plain = ("Prediction: only %d settled windows with usable "
                 "features -- too few to fit or judge a model."
                 % len(tickers))
        farm.ex("INSERT INTO prediction_models(fitted_ts,lane,"
                "train_n,test_n,beats_market,table_json,plain) "
                "VALUES(?,?,?,?,?,?,?)",
                (now, "kalshi", 0, 0, 0, "{}", plain))
        return {"fitted": False, "plain": plain, "train_n": 0,
                "test_n": 0, "beats_market": False}
    cut = tickers[int(len(tickers) * 0.7)]
    cut_ts = min(r["close_ts"] for r in data if r["ticker"] == cut)
    train = [r for r in data if r["close_ts"] < cut_ts]
    test = [r for r in data if r["close_ts"] >= cut_ts]
    cells = {}
    for r in train:
        key = "%s|%s" % (r["dist_bucket"], r["bucket"])
        cell = cells.setdefault(key, {"n": 0, "wins": 0})
        cell["n"] += 1
        cell["wins"] += r["outcome_up"]
    table = {k: {"n": c["n"], "rate": round(c["wins"] / c["n"], 4)}
             for k, c in cells.items() if c["n"]}
    def score(rows, fn):
        if not rows:
            return None, None
        brier = sum((fn(r) - r["outcome_up"]) ** 2 for r in rows) / len(rows)
        mae = sum(abs(fn(r) - r["outcome_up"]) for r in rows) / len(rows)
        return round(brier, 4), round(mae, 4)
    model_brier, model_mae = score(test, lambda r: _predict_from_table(table, r))
    market_brier, market_mae = score(test, lambda r: r["market_prob"])
    beats = bool(model_brier is not None and market_brier is not None
                 and model_brier < market_brier)
    plain = ("Prediction: base-rate model over distance x time "
             "bands, fitted on %d earlier settled windows, tested "
             "on %d later ones. Out-of-sample Brier: model %.3f vs "
             "market price %.3f -- %s."
             % (len({r['ticker'] for r in train}),
                len({r['ticker'] for r in test}),
                model_brier or 0, market_brier or 0,
                "the model beat the market price on the test"
                if beats else
                "the model did NOT beat the market price on the "
                "test, so picks lean on the market price"))
    farm.ex("INSERT INTO prediction_models(fitted_ts,lane,train_n,"
            "test_n,model_brier,market_brier,model_mae,market_mae,"
            "beats_market,table_json,plain) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now, "kalshi", len(train), len(test), model_brier,
             market_brier, model_mae, market_mae, 1 if beats else 0,
             json.dumps(table), plain))
    return {"fitted": True, "plain": plain, "train_n": len(train),
            "test_n": len(test), "model_brier": model_brier,
            "market_brier": market_brier, "beats_market": beats,
            "table": table}


def _model_plain(row):
    return {"fitted": True, "plain": row.get("plain") or "",
            "train_n": row.get("train_n"), "test_n": row.get("test_n"),
            "model_brier": row.get("model_brier"),
            "market_brier": row.get("market_brier"),
            "beats_market": bool(row.get("beats_market")),
            "table": json.loads(row.get("table_json") or "{}")}


def latest_model(farm):
    ensure_schema(farm)
    rows = _rows(farm, "SELECT * FROM prediction_models ORDER BY "
                       "id DESC LIMIT 1")
    return _model_plain(rows[0]) if rows else None


def predict_up(farm, dist_vol, seconds_left, market_prob, now=None):
    """The fitted model's Up chance for one live window, with its
    honest standing: if the model has not beaten the market price
    out-of-sample, the market price is returned as the anchor and
    the result says so."""
    model = latest_model(farm)
    if not model or not model.get("table"):
        return {"prob_up": market_prob, "beats_market": False,
                "source": "market price (no fitted model yet)",
                "test_n": 0}
    row = {"dist_bucket": dist_bucket(dist_vol),
           "bucket": time_bucket(seconds_left),
           "market_prob": market_prob}
    prob = _predict_from_table(model["table"], row)
    if not model["beats_market"]:
        return {"prob_up": market_prob, "beats_market": False,
                "model_prob_up": round(prob, 4),
                "source": "market price (model did not beat it "
                          "out-of-sample)", "test_n": model["test_n"]}
    return {"prob_up": round(prob, 4), "beats_market": True,
            "source": "fitted base-rate model (beat the market "
                      "price out-of-sample)",
            "test_n": model["test_n"]}


def current_features(farm, ticker, now=None, spot=None, target=None,
                     book=None, price=None):
    """Analytics for one live window, computed from recorded data
    and recorded itself (throttled to one row a minute a ticker),
    so the workers' inputs are on the record, not in someone's
    head."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    cache = getattr(farm, "_analytics_series_cache", None)
    if cache and cache[0] == int(now // 60):
        series = cache[1]
    else:
        series = _minute_series(farm, now)
        farm._analytics_series_cache = (int(now // 60), series)
    if book is None:
        rows = _rows(farm, "SELECT yes_bids_json,no_bids_json FROM "
                           "kalshi_orderbooks WHERE ticker=? ORDER "
                           "BY id DESC LIMIT 1", (ticker,))
        if rows:
            try:
                book = {"yes_bids": json.loads(rows[0]["yes_bids_json"] or "[]"),
                        "no_bids": json.loads(rows[0]["no_bids_json"] or "[]")}
            except Exception:
                book = None
    if spot is None:
        spot = _spot_at(series, now)
    vols = {label: _vol_at(series, now, secs) for label, secs in
            (("15m", 900), ("1h", 3600), ("4h", 14400))}
    vol = vols.get("1h")
    left = None
    window = _rows(farm, "SELECT target,close_ts FROM kalshi_windows "
                         "WHERE ticker=?", (ticker,))
    if window:
        target = target if target is not None else window[0]["target"]
        if window[0]["close_ts"]:
            left = max(0.0, window[0]["close_ts"] - now)
    dist_pct = ((spot - target) / target
                if spot and target else None)
    dist_vol = (dist_pct / (vol * math.sqrt(left))
                if dist_pct is not None and vol and left else None)
    closes_5 = [c for t, c in series if now - 300 <= t <= now]
    closes_15 = [c for t, c in series if now - 900 <= t <= now]
    recent = [c for t, c in series if now - 300 <= t <= now]
    features = {
        "volatility": {k: (round(v, 6) if v else None)
                       for k, v in vols.items()},
        "distance_pct": (round(100 * dist_pct, 3)
                         if dist_pct is not None else None),
        "distance_vol_units": (round(dist_vol, 3)
                               if dist_vol is not None else None),
        "seconds_left": left,
        "momentum_5m_pct": (round(100 * (closes_5[-1] / closes_5[0] - 1), 3)
                            if len(closes_5) >= 3 else None),
        "momentum_15m_pct": (round(100 * (closes_15[-1] / closes_15[0] - 1), 3)
                             if len(closes_15) >= 5 else None),
        "recent_average_spot": (round(sum(recent) / len(recent), 2)
                                if recent else None),
        "candle_range_15m_pct": (
            round(100 * (max(closes_15) / min(closes_15) - 1), 3)
            if len(closes_15) >= 5 and min(closes_15) else None),
        "hour_local": time.localtime(now).tm_hour,
        "settlement_note": "Kalshi settles on an average of prices "
                           "near the end, not the last tick, so the "
                           "recent average matters beside the spot.",
    }
    if book:
        yes_bids = book.get("yes_bids") or book.get("bids") or []
        no_bids = book.get("no_bids") or []
        try:
            bid_depth = sum(float(q) for _p, q in yes_bids)
            ask_depth = sum(float(q) for _p, q in no_bids)
            total = bid_depth + ask_depth
            features["book_imbalance"] = (
                round((bid_depth - ask_depth) / total, 3)
                if total else None)
            features["book_depth_contracts"] = round(total, 1)
        except (TypeError, ValueError):
            pass
    if price:
        from .picks import fee_per
        features["fee_per_contract"] = round(fee_per(price), 4)
    last = _rows(farm, "SELECT ts FROM analytics_features WHERE "
                       "ticker=? ORDER BY id DESC LIMIT 1", (ticker,))
    if not last or now - (last[0]["ts"] or 0) >= 60:
        farm.ex("INSERT INTO analytics_features(ts,ticker,lane,"
                "features) VALUES(?,?,?,?)",
                (now, ticker, "kalshi", json.dumps(features)))
    return features


def analytics_status(farm, now=None):
    """Gathering / Analytics / Prediction, named honestly for the
    screen: what sources, how fresh, what features, and how the
    fitted model scored against the market price."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    model = latest_model(farm)
    feats = _rows(farm, "SELECT features,ts FROM analytics_features "
                        "ORDER BY id DESC LIMIT 1")
    latest = json.loads(feats[0]["features"]) if feats else {}
    return {"model": model, "latest_features": latest,
            "features_ts": feats[0]["ts"] if feats else None,
            "plain_model": (model or {}).get("plain")
            or "Prediction: no fitted model yet."}
