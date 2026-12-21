"""The packet brain: base rates and calibration fits measured
from downloaded real history, shipped as one small data file and
imported into the farm's own tables.

What the packets are: large real corpora (the Becker prediction
market archive, Kalshi's official settled-market history, the
DegenHedge KXBTC15M settlement set, the Polymarket resolved
market corpus, Kraken spot history) were processed OFF the live
path into two compact products:

* a base-rate table -- band x category x time-to-settlement x
  volume tier cells, each with the real win rate of prices in
  that cell, and
* one calibration fit per lane, fitted on an earlier slice of
  the corpus and scored on a later slice it never saw.

The discipline the research demands is enforced here, in code:
a fit only steers picks when its held-out score actually beat
both the raw number and the market price.  A fit that did not
improve out-of-sample accuracy is kept on file with its verdict
-- and packet_correction() returns None for it, so it cannot
move a single pick.  When a fit does steer, the correction is
shrunk toward the market price by its measured skill, so a
small proven edge moves the number a little, never a lot.

Nothing here talks to a provider.  The file is versioned; a
newer packet file imports over the older one and the library
says which version wrote each entry.
"""
import json
import math
import os
import time

VERSION = "packets-v1"
_DATA_PATH = os.path.join(os.path.dirname(__file__), "data",
                          "packets_v1.json")
# The v2 packet file (v2.4.2 merge): Polymarket + all-coins cells
# measured from the real corpora on disk. It imports OVER v1 as a
# second versioned pass -- v1's Kalshi cells and fit stay on file
# under their own version, and packets_v1.json stays on disk
# untouched as the prior version. The v2 file's own version label
# is the marker; a farm whose data folder has no v2 file simply
# never imports it.
VERSION_V2 = "packets-v2-polymarket-coins-allcoins"
_DATA_NAME_V2 = "packets_v2_polymarket_coins_allcoins.json"


def _data_path_v2():
    return os.path.join(os.path.dirname(_DATA_PATH), _DATA_NAME_V2)


# The v3 packet file (v2.4.4): the Phase-1 evidence pass of
# 2026-12-20 -- cells and fits re-measured on the corpora on
# hand with pre-declared chronological train/test splits
# (Polymarket's full 39.5M-row row-level record; the Kalshi
# 15-minute record from XP's own settled windows).  Same
# import discipline as v2: a third versioned pass over v1+v2,
# each version's rows kept under its own label.
VERSION_V3 = "packets-v3-phase1-evidence"
_DATA_NAME_V3 = "packets_v3.json"


def _data_path_v3():
    return os.path.join(os.path.dirname(_DATA_PATH), _DATA_NAME_V3)

SCHEMA = """
CREATE TABLE IF NOT EXISTS base_rates(
    id INTEGER PRIMARY KEY, lane TEXT, band_lo REAL, band_hi REAL,
    category TEXT, horizon TEXT, vol_tier TEXT, n INTEGER,
    wins INTEGER, rate REAL, price_mean REAL, brier REAL,
    source TEXT, version TEXT, imported_ts REAL);
CREATE INDEX IF NOT EXISTS base_rates_lookup ON base_rates(
    lane, category, horizon, vol_tier, band_lo);
CREATE TABLE IF NOT EXISTS calibration_fits(
    id INTEGER PRIMARY KEY, lane TEXT, method TEXT,
    params_json TEXT, train_n INTEGER, test_n INTEGER,
    brier_raw REAL, brier_market REAL, brier_cal REAL,
    skill REAL, steers INTEGER, fitted_ts REAL,
    source TEXT, version TEXT, plain TEXT);
CREATE TABLE IF NOT EXISTS packets_meta(
    key TEXT PRIMARY KEY, value TEXT);
"""


def ensure_schema(farm):
    with farm.lock:
        farm.db.executescript(SCHEMA)
        farm.db.commit()


def _meta(farm, key):
    row = farm.one("SELECT value FROM packets_meta WHERE key=?",
                   (key,))
    return row["value"] if row else None


def ensure_packets(farm):
    """Import the bundled packet files, once per version.  Safe
    to call on every cycle: after the first import each is one
    indexed lookup.  v1 imports first, then the v2 file (the live
    packet file since the v2.4.2 merge) imports over it under its
    own version label; each version's rows are deleted and
    rewritten only under that version, so the prior version's
    cells and fits stay on file.  Returns the v1 version or the
    one on file."""
    ensure_schema(farm)
    have = _meta(farm, "version")
    if have != VERSION:
        if _import_packet_file(farm, _DATA_PATH, VERSION, "version"):
            have = VERSION
    if _meta(farm, "version_v2") != VERSION_V2:
        _import_packet_file(farm, _data_path_v2(), VERSION_V2,
                            "version_v2")
    if _meta(farm, "version_v3") != VERSION_V3:
        _import_packet_file(farm, _data_path_v3(), VERSION_V3,
                            "version_v3")
    return have


def _import_packet_file(farm, path, version, meta_key):
    """One versioned packet file into the farm's tables.  Returns
    True when the file was there, carried the expected version
    label, and imported."""
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return False
    if payload.get("version") != version:
        return False
    now = time.time()
    with farm.lock:
        farm.db.execute("DELETE FROM base_rates WHERE version=?",
                        (version,))
        farm.db.execute("DELETE FROM calibration_fits "
                        "WHERE version=?", (version,))
        for cell in payload.get("base_rates", []):
            farm.db.execute(
                "INSERT INTO base_rates(lane,band_lo,band_hi,"
                "category,horizon,vol_tier,n,wins,rate,price_mean,"
                "brier,source,version,imported_ts) VALUES"
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cell["lane"], cell["band_lo"], cell["band_hi"],
                 cell.get("category") or "all",
                 cell.get("horizon") or "all",
                 cell.get("vol_tier") or "all",
                 int(cell["n"]), int(cell["wins"]),
                 float(cell["rate"]), cell.get("price_mean"),
                 cell.get("brier"), cell.get("source") or "",
                 version, now))
        if payload.get("coin_reference"):
            farm.db.execute(
                "INSERT INTO packets_meta(key,value) VALUES"
                "('coin_reference',?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value",
                (json.dumps(payload["coin_reference"]),))
        for fit in payload.get("fits", []):
            farm.db.execute(
                "INSERT INTO calibration_fits(lane,method,"
                "params_json,train_n,test_n,brier_raw,brier_market,"
                "brier_cal,skill,steers,fitted_ts,source,version,"
                "plain) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fit["lane"], fit["method"],
                 json.dumps(fit.get("params") or {}),
                 int(fit.get("train_n") or 0),
                 int(fit.get("test_n") or 0),
                 fit.get("brier_raw"), fit.get("brier_market"),
                 fit.get("brier_cal"), fit.get("skill"),
                 1 if fit.get("steers") else 0,
                 fit.get("fitted_ts") or now,
                 fit.get("source") or "", version,
                 fit.get("plain") or ""))
        farm.db.execute(
            "INSERT INTO packets_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (meta_key, version))
        farm.db.commit()
    return True


def base_rate(farm, lane, prob, category=None, horizon=None,
              vol_tier=None):
    """The packet base rate for the cell this price falls in,
    with an honest fallback chain: exact cell, then drop volume
    tier, then horizon, then category (the 'all' cell).  Returns
    the cell dict or None when the packets hold nothing."""
    ensure_packets(farm)
    if prob is None:
        return None
    tries = [(category, horizon, vol_tier),
             (category, horizon, None),
             (category, None, None),
             ("all", None, None),
             (None, None, None)]
    seen = set()
    for cat, hor, tier in tries:
        key = (cat, hor, tier)
        if key in seen:
            continue
        seen.add(key)
        sql = ("SELECT * FROM base_rates WHERE lane=? AND "
               "band_lo<=? AND band_hi>?")
        args = [lane, float(prob), float(prob)]
        for col, val in (("category", cat), ("horizon", hor),
                         ("vol_tier", tier)):
            if val is not None:
                sql += " AND %s=?" % col
                args.append(val)
        sql += " ORDER BY n DESC LIMIT 1"
        row = farm.one(sql, tuple(args))
        if row:
            return dict(row)
    return None


def _apply_fit(fit, raw):
    params = json.loads(fit["params_json"] or "{}")
    method = fit["method"]
    if method == "platt":
        a = float(params.get("a", 1.0))
        b = float(params.get("b", 0.0))
        p = min(max(float(raw), 1e-6), 1 - 1e-6)
        x = math.log(p / (1 - p))
        return 1.0 / (1.0 + math.exp(-(a * x + b)))
    if method == "isotonic":
        knots = params.get("knots") or []
        if not knots:
            return float(raw)
        val = knots[0][1]
        for x, v in knots:
            if raw >= x:
                val = v
            else:
                break
        return float(val)
    if method == "band":
        for lo, hi, rate in params.get("cells") or []:
            if lo <= raw < hi:
                return float(rate)
        return float(raw)
    return float(raw)


def active_fit(farm, lane):
    """The newest packet fit for a lane, steering or not -- the
    record of what the packets measured there."""
    ensure_packets(farm)
    row = farm.one("SELECT * FROM calibration_fits WHERE lane=? "
                   "ORDER BY id DESC LIMIT 1", (lane,))
    return dict(row) if row else None


def packet_correction(farm, lane, raw_prob, market_price=None):
    """Correct one raw chance from the packet fit -- ONLY when
    the fit earned it out-of-sample.  Returns None when no fit
    steers (the caller keeps its existing number and the fit's
    verdict stays on file).  When it steers, the fitted value is
    shrunk toward the market price (or toward the raw number
    when no market price exists) by the fit's measured skill:
    skill is the held-out Brier improvement over the market
    price, so a fit that barely beat the market barely moves
    the number."""
    raw = raw_prob
    if raw is None:
        return None
    fit = active_fit(farm, lane)
    if not fit or not fit.get("steers"):
        return None
    fitted = _apply_fit(fit, float(raw))
    skill = fit.get("skill")
    w = 0.0 if skill is None else max(0.0, min(1.0, float(skill)))
    if w <= 0:
        return None
    anchor = (float(market_price) if market_price is not None
              else float(raw))
    corrected = w * fitted + (1.0 - w) * anchor
    corrected = max(0.01, min(0.99, corrected))
    return {"prob": round(corrected, 6), "fitted": round(fitted, 6),
            "weight": round(w, 4), "anchor": round(anchor, 6),
            "fit_id": fit["id"], "method": fit["method"],
            "plain": ("Packet fit (%s, %s held-out chances) "
                      "corrected %.0f%% toward %.0f%%; weight %.0f%% "
                      "by its measured edge over the market price."
                      % (fit["method"], format(fit.get("test_n") or 0, ","),
                         100 * float(raw), 100 * corrected, 100 * w))}


def coin_reference(farm):
    """The spot-history reference packet (monthly realized
    volatility regimes from downloaded exchange history), or
    None when no packet file carried one."""
    ensure_packets(farm)
    raw = _meta(farm, "coin_reference")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def packets_summary(farm, now=None):
    """Per-lane packet lines for the library and the accuracy
    report: what was loaded, from which corpus, and each fit's
    verdict in plain words."""
    ensure_packets(farm)
    out = {"version": _meta(farm, "version_v3")
           or _meta(farm, "version_v2")
           or _meta(farm, "version"), "lanes": {}}
    rows = farm.q("SELECT lane, source, COUNT(*) cells, "
                  "SUM(n) samples, MIN(band_lo) lo FROM base_rates "
                  "GROUP BY lane, source")
    for r in rows:
        lane = out["lanes"].setdefault(r["lane"], {"cells": 0,
                                       "samples": 0, "sources": []})
        lane["cells"] += int(r["cells"] or 0)
        lane["samples"] += int(r["samples"] or 0)
        if r["source"] and r["source"] not in lane["sources"]:
            lane["sources"].append(r["source"])
    fit_lanes = farm.q("SELECT DISTINCT lane FROM calibration_fits")
    for r in fit_lanes:
        out["lanes"].setdefault(r["lane"], {"cells": 0, "samples": 0,
                                            "sources": []})
    for lane in list(out["lanes"]):
        fit = active_fit(farm, lane)
        if fit:
            out["lanes"][lane]["fit"] = {
                "method": fit["method"], "steers": bool(fit["steers"]),
                "train_n": fit["train_n"], "test_n": fit["test_n"],
                "brier_raw": fit["brier_raw"],
                "brier_market": fit["brier_market"],
                "brier_cal": fit["brier_cal"],
                "plain": fit["plain"]}
    return out
