"""Learning from the packets' NEGATIVE evidence: the packet
worker's second job.

The packet brain (packets.py) ships two real-history products:
base-rate cells (band x category x horizon x volume tier, each
with the real win rate of prices in that cell) and one calibration
fit per lane.  The discipline packets.py was built under used a
fit's sign as a gate: a fit that beat the market price
out-of-sample may steer, and a fit that did not "does not steer"
-- it changes nothing.  The base-rate cells got the same
treatment one level down: accuracy.band_verdict lets a packet
cell corroborate a verdict the program's own record already
reached, and alone it changes nothing.

That throws the loudest evidence away.  A negative packet record
is not no information: it is a measured, signed record of where
prices in a cell systematically overstated what actually
happened, and by how much.  This module is the worker that
learns from exactly that, in ONE direction only (Joshua,
2026-12-19, final): negative evidence corrects, demands, shrinks
and stands cells down.  Positive evidence keeps exactly the
behavior it has always had -- packets.packet_correction and the
steering verdict are untouched by this module, and nothing here
can ease a bar, raise a chance, or enlarge a size because
evidence was positive.  A correction here can only take
confidence away, never manufacture it (the same one-direction
rule picks.py already keeps for thin records).

Two mechanisms, both driven by the cell's own measured numbers:

* SIGNED CORRECTION.  A cell whose realized rate ran BELOW the
  mean price paid in it (bias = rate - price_mean < 0) measured
  prices in that cell overstating the win chance by -bias.  A
  model chance priced in that cell is corrected by that bias,
  shrunk by the cell's own evidence weight n / (n + SHRINK) --
  the same pseudo-outcome shrink learning.py's band calibration
  already uses, so a handful of samples moves the number a
  little and a real pattern moves it by nearly the whole
  measured amount.  The correction is a fact applied, not a
  strategy: it applies whether or not any counter (below)
  proves out.

* THE COUNTER.  Where a cell's record shows a setup reliably
  losing, the counter the record itself supports is a demand
  for more edge in that cell equal to the measured shortfall
  (price_mean - rate), with size shrunk to the share of the
  price the record justifies (rate / price_mean).  A counter is
  a strategy, so it must PROVE itself before it steers a live
  pick, on the packets' own pre-declared split discipline (the
  fits declare it: fitted on the earliest 70% of chances,
  scored on the latest 30% never seen): the counter is derived
  from the packet cell, then replayed over graded chances in
  the cell's band from the packet's row-level record in the
  farm, split 70/30 by time.  It ships only if, on the held-out
  slice, demanding the shortfall turns the cell's after-fee
  result non-negative where taking the raw chances lost money.
  If the demand cannot recover but the raw chances still lose
  out-of-sample, the proven counter is to stand the cell down.
  If the raw chances did NOT lose on the held-out slice, the
  negative record did not hold, no counter ships, and the
  verdict is recorded as unproven -- the correction above
  still applies, because a measured bias is a fact.

Traceability: every chance correction rides on the pick's own
band-calibration record (the full cell, the measured values,
the packet version, before/after -- the same place the
positive fit's record already rides).  Every counter state
change is written to the shared allocation_adjustments record
with before/after and the evidence pack, and the counter
itself lives in packet_counters with its train/test proof
numbers, so any "why did it do that" has an answer in the
record.
"""
import json
import math
import os
import time

from . import packets

# The program's own shrink convention (learning.CALIBRATION_
# SHRINK): a measured rate is trusted in proportion to the
# evidence behind it, n / (n + SHRINK) of the way.
SHRINK = 25.0

# The packets' own declared split: fits are fitted on the
# earliest 70% of chances and scored on the latest 30%.
TRAIN_SHARE = 0.70

# Kalshi's published taker-fee coefficient (trading.taker_fee:
# 0.07 x P x (1-P) per contract) -- a venue fact, used to judge
# counter replays over the Kalshi history rows after fees.
KALSHI_FEE_COEF = 0.07

SCHEMA = """
CREATE TABLE IF NOT EXISTS packet_counters(
    id INTEGER PRIMARY KEY, lane TEXT, band_lo REAL,
    band_hi REAL, category TEXT, horizon TEXT, vol_tier TEXT,
    kind TEXT, extra_demand REAL, size_factor REAL,
    status TEXT, shortfall REAL, train_n INTEGER,
    test_n INTEGER, test_raw REAL, test_counter REAL,
    packet_version TEXT, updated_ts REAL, plain TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS packet_counters_cell
    ON packet_counters(lane, band_lo, band_hi, category,
                       horizon, vol_tier);
CREATE TABLE IF NOT EXISTS packet_counter_reviews(
    id INTEGER PRIMARY KEY, ts REAL, lane TEXT, summary TEXT);
-- The shared adjustments record (allocation.py's table; the
-- counter's state changes are written there like every other
-- analyst's, so it is ensured here too -- a farm that has not
-- run the allocation review yet still records them).
CREATE TABLE IF NOT EXISTS allocation_adjustments(
    id INTEGER PRIMARY KEY, ts REAL, platform TEXT, param TEXT,
    before_value REAL, after_value REAL, evidence TEXT,
    reason TEXT);
"""

REVIEW_THROTTLE = 600.0     # seconds; the records pass cadence


def ensure_schema(farm):
    with farm.lock:
        farm.db.executescript(SCHEMA)
        farm.db.commit()


def _packet_version(farm):
    try:
        row = farm.one("SELECT value FROM packets_meta WHERE "
                       "key='version_v3'")
        if row:
            return row["value"]
        row = farm.one("SELECT value FROM packets_meta WHERE "
                       "key='version_v2'")
        if row:
            return row["value"]
        row = farm.one("SELECT value FROM packets_meta WHERE "
                       "key='version'")
        return row["value"] if row else packets.VERSION
    except Exception:
        return packets.VERSION


# ------------------------------------------------------------------
# The cell's measured record
# ------------------------------------------------------------------

def _cell_for(farm, lane, price, category=None, horizon=None,
              vol_tier=None):
    """The packet cell a price falls in, by packets.base_rate's
    own fallback chain -- but READ-ONLY and commit-free.
    packets.base_rate ensures and imports the packets (and its
    ensure_schema commits), which a read inside pick
    evaluation may never do: a pick batch is one commit or
    none.  Importing stays the job of the paths that already
    did it (band calibration's fit path, the learning cycle);
    until the packets are imported this simply finds no cell."""
    if price is None:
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
        args = [lane, float(price), float(price)]
        for col, val in (("category", cat), ("horizon", hor),
                         ("vol_tier", tier)):
            if val is not None:
                sql += " AND %s=?" % col
                args.append(val)
        sql += " ORDER BY n DESC LIMIT 1"
        try:
            row = farm.one(sql, tuple(args))
        except Exception:
            return None
        if row:
            return dict(row)
    return None



def measure_cell(cell):
    """One base-rate cell's measured record, or None when the
    cell carries no usable measurement.  bias is the signed gap
    between what prices in the cell implied and what actually
    happened; weight is how much of that bias the cell's own
    sample size earns (the house shrink convention)."""
    if not cell:
        return None
    n = int(cell.get("n") or 0)
    rate = cell.get("rate")
    price_mean = cell.get("price_mean")
    if n <= 0 or rate is None or price_mean is None:
        return None
    rate = float(rate)
    price_mean = float(price_mean)
    bias = rate - price_mean
    weight = n / (n + SHRINK)
    return {"n": n, "rate": round(rate, 6),
            "price_mean": round(price_mean, 6),
            "bias": round(bias, 6),
            "weight": round(weight, 4),
            "negative": bias < 0,
            "shortfall": round(-bias, 6) if bias < 0 else 0.0,
            "band_lo": cell.get("band_lo"),
            "band_hi": cell.get("band_hi"),
            "category": cell.get("category") or "all",
            "horizon": cell.get("horizon") or "all",
            "vol_tier": cell.get("vol_tier") or "all",
            "source": cell.get("source") or "",
            "cell_id": cell.get("id")}


def negative_correction(farm, lane, prob, price, category=None,
                        horizon=None, vol_tier=None):
    """Correct one model chance by its packet cell's measured
    NEGATIVE bias -- or return None, changing nothing, when the
    cell is missing, carries no measurement, or is not negative
    (positive cells keep exactly today's behavior; this worker
    never raises a chance).  The correction moves the chance
    toward what the packet record says actually happened in
    that cell, by the measured amount the cell's own sample
    size earns."""
    if prob is None or price is None:
        return None
    cell = _cell_for(farm, lane, price, category=category,
                     horizon=horizon, vol_tier=vol_tier)
    m = measure_cell(cell)
    if not m or not m["negative"]:
        return None
    before = float(prob)
    after = before + m["bias"] * m["weight"]
    after = max(0.01, min(0.99, after))
    if after > before:      # one direction only, by construction
        after = before
    return {"prob": round(after, 6), "before": round(before, 6),
            "cell": m, "packet_version": _packet_version(farm),
            "plain": ("Packet cell %s-%s (%s, %s chances): prices "
                      "there averaged %.0f%% but actually won "
                      "%.0f%%, so this chance is corrected down "
                      "from %.0f%% to %.0f%% by the measured gap."
                      % (m["band_lo"], m["band_hi"], m["category"],
                         format(m["n"], ","), 100 * m["price_mean"],
                         100 * m["rate"], 100 * before,
                         100 * after))}


# ------------------------------------------------------------------
# The counter: derived from the negative record, proven held-out
# ------------------------------------------------------------------

def _fee(price, fee_coef):
    return fee_coef * price * (1.0 - price)


def replay(rows, extra_demand, fee_coef):
    """Total after-fee result, per offered chance, of taking the
    rows whose model edge after fees clears extra_demand.
    Refused chances contribute 0, so a policy cannot win by
    cherry-picking: it is judged over every chance offered."""
    total = 0.0
    taken = 0
    for r in rows:
        price = float(r["price"])
        edge = float(r["model"]) - price - _fee(price, fee_coef)
        if edge >= extra_demand:
            taken += 1
            total += (1.0 if r["won"] else 0.0) - price \
                - _fee(price, fee_coef)
    return {"total": round(total, 6), "taken": taken,
            "offered": len(rows)}


def split_rows(rows):
    """The packets' pre-declared split: earliest TRAIN_SHARE by
    time is the fitting slice, the latest slice is the held-out
    judgement.  Declared here, before any counter is derived,
    and the same for every cell."""
    rows = sorted(rows, key=lambda r: r.get("ts") or 0)
    cut = int(len(rows) * TRAIN_SHARE)
    return rows[:cut], rows[cut:]


def prove_counter(cell_measurement, train_rows, test_rows,
                  fee_coef):
    """Derive the counter the cell's negative record supports
    and judge it on the held-out slice it never saw.

    The candidate demand is the cell's measured shortfall; the
    candidate size factor is the share of the price the record
    justifies.  Verdicts:
    * the raw chances did not lose on the held-out slice ->
      the negative record did not hold; NO counter ships.
    * demanding the shortfall turns the held-out result
      non-negative -> the demand counter is proven.
    * the demand cannot recover but the raw chances lose ->
      standing the cell down is the proven counter (it avoids
      a measured, held-out loss).
    Returns the verdict dict either way; the caller records it
    whether or not a counter ships."""
    m = cell_measurement
    shortfall = float(m["shortfall"])
    raw = replay(test_rows, 0.0, fee_coef)
    verdict = {"shortfall": shortfall, "train_n": len(train_rows),
               "test_n": len(test_rows), "test_raw": raw,
               "test_counter": None, "kind": None,
               "extra_demand": None, "size_factor": None,
               "status": "unproven"}
    if raw["total"] >= 0:
        verdict["plain"] = (
            "On the held-out slice the raw chances in this cell "
            "did not lose (%.4f over %d chances), so the packet "
            "cell's negative record did not hold out-of-sample "
            "and no counter ships; the cell's measured-bias "
            "correction still applies." % (raw["total"],
                                           raw["offered"]))
        return verdict
    demanded = replay(test_rows, shortfall, fee_coef)
    verdict["test_counter"] = demanded
    if demanded["total"] >= 0 and demanded["taken"] > 0:
        factor = 1.0
        if m["price_mean"]:
            factor = min(1.0, m["rate"] / m["price_mean"])
        verdict.update(
            {"status": "proven", "kind": "extra_demand",
             "extra_demand": round(shortfall, 6),
             "size_factor": round(factor, 4),
             "plain": ("Counter proven on the held-out slice: "
                       "demanding the cell's measured shortfall "
                       "(%.4f more edge) turns %d held-out chances "
                       "from %.4f to %.4f after fees; size in "
                       "this cell rides at %.0f%% of full, the "
                       "share of the price the record justifies."
                       % (shortfall, demanded["offered"],
                          raw["total"], demanded["total"],
                          100 * factor))})
        return verdict
    verdict.update(
        {"status": "proven", "kind": "stand_down",
         "extra_demand": None, "size_factor": 0.0,
         "plain": ("Counter proven on the held-out slice: even "
                   "demanding the cell's measured shortfall "
                   "(%.4f) cannot recover (%d held-out chances "
                   "still total %.4f after fees), while taking "
                   "the raw chances loses %.4f -- so this cell "
                   "stands down until new packet evidence says "
                   "otherwise." % (shortfall, demanded["offered"],
                                   demanded["total"],
                                   raw["total"]))})
    return verdict


# ------------------------------------------------------------------
# Row-level record for the proof, per lane
# ------------------------------------------------------------------

def _band_rows_kalshi(farm, band_lo, band_hi):
    """Graded chances in one price band from the packet's own
    row-level record in the farm: the downloaded Kalshi history
    the recorder replayed (the corpus the Kalshi packets were
    measured from), in time order."""
    try:
        exists = farm.one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='kalshi_history_calibration'")
    except Exception:
        exists = None
    if not exists:
        return []
    rows = farm.q(
        "SELECT predicted_up, outcome_up, ts, yes_ask FROM "
        "kalshi_history_calibration WHERE predicted_up IS NOT "
        "NULL AND outcome_ts IS NOT NULL AND yes_ask>=? AND "
        "yes_ask<? ORDER BY ts", (band_lo, band_hi))
    return [{"model": float(r["predicted_up"]),
             "price": float(r["yes_ask"]),
             "won": 1 if r["outcome_up"] else 0,
             "ts": r["ts"]} for r in rows]


def _rowlevel_path(farm):
    """Where the Polymarket row-level record lives for this
    farm, or None: a saved setting wins, then the farm's own
    data folder. Deliberately NO build-tree candidate (v2.4.2
    merge decision): the record is 39.46M rows living in the
    build tree's phase2-data folder, and a tree-relative guess
    would drag it into every fixture farm and test process on
    the build machine -- the counter review replays each
    negative cell against its whole band, so an uninvited read
    costs minutes-to-hours and gigabytes. Pointing a real farm
    at the record (the setting, or placing the file in its
    data folder) is a deployment act on that farm, recorded
    there; the mechanism is identical either way."""
    try:
        saved = farm.get_setting("polymarket_rowlevel_path", "")
    except Exception:
        saved = ""
    if saved:
        # An explicit pointer is authoritative: where it says
        # the record is, is where it is -- a wrong pointer means
        # no record, never a silent fall-through to another disk.
        return saved if os.path.exists(saved) else None
    data_dir = getattr(farm, "data_dir", None)
    if data_dir:
        path = os.path.join(
            str(data_dir), "polymarket_rowlevel.parquet")
        if os.path.exists(path):
            return path
    return None


_BAND_ROWS_CACHE = {"key": None, "rows": None}


def _band_rows_polymarket(farm, band_lo, band_hi):
    """Graded chances in one price band from the Polymarket
    row-level record: 39,463,033 graded trades built from the
    Becker archive (polymarket_rowlevel.parquet; its build
    record sits beside it). Each row's model probability is the
    packet band map's own rate for the row's cell -- the
    packets.base_rate lookup with the row's category, horizon
    and volume tier -- the same construction by which the
    Kalshi rows take their model from the farm's recorded
    prediction. Rows whose cell the packets do not carry are
    skipped: no model, no row. Read with pyarrow when it is
    available; without it, or without the file on this machine,
    the lane has no row-level record yet and its counters stay
    unproven, exactly as before -- the cell correction still
    applies."""
    path = _rowlevel_path(farm)
    if not path:
        return []
    cache_key = (path, float(band_lo), float(band_hi))
    if _BAND_ROWS_CACHE.get("key") == cache_key:
        return _BAND_ROWS_CACHE["rows"]
    try:
        import pyarrow.parquet as pq
    except Exception:
        return []
    rates = {}
    out = []
    try:
        # Streamed in batches: the record is 39.46M rows and a
        # deep band holds millions -- the whole table never
        # lands in memory at once, only this band's rows do.
        pf = pq.ParquetFile(path)
        lo_f, hi_f = float(band_lo), float(band_hi)
        for batch in pf.iter_batches(
                batch_size=65536,
                columns=["ts", "yes_price", "yes_won", "category",
                         "horizon", "vol_tier"]):
            for r in batch.to_pylist():
                price = float(r["yes_price"])
                if not (lo_f <= price < hi_f):
                    continue
                key = (r.get("horizon") or "all",
                       r.get("vol_tier") or "all", int(price * 20))
                if key not in rates:
                    cell = packets.base_rate(
                        farm, "polymarket", price,
                        category=r.get("category") or "all",
                        horizon=r.get("horizon") or "all",
                        vol_tier=r.get("vol_tier") or "all")
                    rates[key] = float(cell["rate"]) if cell else None
                model = rates[key]
                if model is None:
                    continue
                out.append({"model": model, "price": price,
                            "won": 1 if r["yes_won"] else 0,
                            "ts": float(r["ts"])})
    except Exception:
        return []
    out.sort(key=lambda row: row["ts"])
    # One band cached at a time: the counter review walks cells
    # ordered by band, so the band it is proving is read once,
    # and a deep band's rows never pile up beside the next one's.
    _BAND_ROWS_CACHE["key"] = cache_key
    _BAND_ROWS_CACHE["rows"] = out
    return out


def band_rows(farm, lane, band_lo, band_hi):
    """The row-level graded record behind a lane's packet
    cells, or [] when the farm holds none for that lane (its
    counters then cannot be proven and do not ship -- the cell
    correction still applies). Kalshi reads its record from the
    farm's own history table; Polymarket reads the row-level
    parquet record where it is on disk (v2.4.2 merge)."""
    if lane == "kalshi":
        return _band_rows_kalshi(farm, band_lo, band_hi)
    if lane == "polymarket":
        return _band_rows_polymarket(farm, band_lo, band_hi)
    return []


# ------------------------------------------------------------------
# Counter storage and the review (the records-pass worker)
# ------------------------------------------------------------------

def _cell_key(m):
    return (m["band_lo"], m["band_hi"], m["category"],
            m["horizon"], m["vol_tier"])


def counter_row(farm, lane, m):
    """The stored counter for one cell, or None.  READ-ONLY and
    commit-free: this runs inside pick evaluation, where the
    batch's atomicity is law (one batch, one commit) -- it must
    never ensure schema or write.  Before the review has run
    (no table yet) there is simply no counter."""
    lo, hi, cat, hor, tier = _cell_key(m)
    try:
        row = farm.one(
            "SELECT * FROM packet_counters WHERE lane=? AND "
            "band_lo=? AND band_hi=? AND category=? AND "
            "horizon=? AND vol_tier=?",
            (lane, lo, hi, cat, hor, tier))
    except Exception:
        return None
    return dict(row) if row else None


def active_counter(farm, lane, price, category=None, horizon=None,
                   vol_tier=None):
    """The PROVEN counter steering this chance's cell, or None.
    Unproven counters never steer.  Stand-down and extra-demand
    counters are returned with their kind and values; the
    caller applies them at its own decision seam and the
    counter's plain line says why."""
    if price is None:
        return None
    cell = _cell_for(farm, lane, price, category=category,
                     horizon=horizon, vol_tier=vol_tier)
    m = measure_cell(cell)
    if not m or not m["negative"]:
        return None
    row = counter_row(farm, lane, m)
    if not row or row.get("status") != "proven":
        return None
    return {"kind": row["kind"],
            "extra_demand": row.get("extra_demand"),
            "size_factor": row.get("size_factor"),
            "shortfall": row.get("shortfall"),
            "packet_version": row.get("packet_version"),
            "cell": m, "plain": row.get("plain") or ""}


def _store_counter(farm, lane, m, verdict, version, now):
    lo, hi, cat, hor, tier = _cell_key(m)
    old = counter_row(farm, lane, m)
    farm.ex(
        "INSERT INTO packet_counters(lane,band_lo,band_hi,"
        "category,horizon,vol_tier,kind,extra_demand,size_factor,"
        "status,shortfall,train_n,test_n,test_raw,test_counter,"
        "packet_version,updated_ts,plain) VALUES(?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(lane,band_lo,band_hi,"
        "category,horizon,vol_tier) DO UPDATE SET kind=excluded."
        "kind, extra_demand=excluded.extra_demand, size_factor="
        "excluded.size_factor, status=excluded.status, shortfall="
        "excluded.shortfall, train_n=excluded.train_n, test_n="
        "excluded.test_n, test_raw=excluded.test_raw, "
        "test_counter=excluded.test_counter, packet_version="
        "excluded.packet_version, updated_ts=excluded.updated_ts,"
        " plain=excluded.plain",
        (lane, lo, hi, cat, hor, tier, verdict.get("kind"),
         verdict.get("extra_demand"), verdict.get("size_factor"),
         verdict["status"], verdict["shortfall"],
         verdict["train_n"], verdict["test_n"],
         (verdict.get("test_raw") or {}).get("total"),
         (verdict.get("test_counter") or {}).get("total"),
         version, now, verdict.get("plain") or ""))
    changed = (
        not old or old.get("status") != verdict["status"]
        or old.get("kind") != verdict.get("kind")
        or (old.get("extra_demand") or 0) != (
            verdict.get("extra_demand") or 0)
        or (old.get("size_factor") or 0) != (
            verdict.get("size_factor") or 0))
    if changed:
        param = "packet_counter:%s-%s:%s:%s:%s:%s" % (
            lo, hi, cat, hor, tier, verdict.get("kind")
            or "unproven")
        before = (old or {}).get("extra_demand")
        if (old or {}).get("kind") == "stand_down":
            before = 1.0
        after = verdict.get("extra_demand")
        if verdict.get("kind") == "stand_down":
            after = 1.0
        farm.ex(
            "INSERT INTO allocation_adjustments(ts,platform,"
            "param,before_value,after_value,evidence,reason) "
            "VALUES(?,?,?,?,?,?,?)",
            (now, lane, param, before, after,
             json.dumps({"cell": m, "verdict": {
                 "status": verdict["status"],
                 "kind": verdict.get("kind"),
                 "shortfall": verdict["shortfall"],
                 "train_n": verdict["train_n"],
                 "test_n": verdict["test_n"],
                 "test_raw": verdict.get("test_raw"),
                 "test_counter": verdict.get("test_counter")},
                 "packet_version": version}, default=str),
             verdict.get("plain") or ""))
    return changed


def review_lane(farm, lane, now, fee_coef=None):
    """One lane's counter review: every negative packet cell is
    measured, its counter derived and judged on the held-out
    slice of the band's row-level record.  Cells with no
    row-level record in the farm are measured and recorded as
    unproven-by-no-rows in the summary -- their counters cannot
    ship, and the summary says so in plain words."""
    ensure_schema(farm)
    packets.ensure_packets(farm)
    version = _packet_version(farm)
    if fee_coef is None:
        fee_coef = KALSHI_FEE_COEF if lane == "kalshi" else 0.0
    cells = farm.q("SELECT * FROM base_rates WHERE lane=? "
                   "ORDER BY band_lo, category, horizon, vol_tier",
                   (lane,))
    moved, proven, unproven, no_rows = [], 0, 0, 0
    for cell in cells:
        m = measure_cell(dict(cell))
        if not m or not m["negative"]:
            continue
        rows = band_rows(farm, lane, m["band_lo"], m["band_hi"])
        if not rows:
            no_rows += 1
            continue
        train, test = split_rows(rows)
        if not train or not test:
            unproven += 1
            continue
        verdict = prove_counter(m, train, test, fee_coef)
        if verdict["status"] == "proven":
            proven += 1
        else:
            unproven += 1
        if _store_counter(farm, lane, m, verdict, version, now):
            moved.append({"cell": _cell_key(m),
                          "kind": verdict.get("kind"),
                          "status": verdict["status"]})
    summary = (
        "Packet counter review (%s, %s): %d negative cells "
        "measured; %d counters proven, %d unproven on the "
        "held-out slice, %d cells with no row-level record in "
        "the farm (their counters cannot ship yet; their "
        "measured-bias corrections still apply)."
        % (lane, version, proven + unproven + no_rows, proven,
           unproven, no_rows))
    farm.ex("INSERT INTO packet_counter_reviews(ts,lane,summary)"
            " VALUES(?,?,?)", (now, lane, summary))
    return {"lane": lane, "summary": summary, "moved": moved,
            "proven": proven, "unproven": unproven,
            "no_rows": no_rows}


def review_all(farm, now=None, force=False):
    """The packet worker's review, on the records pass.  Runs
    for the lanes the packets cover; throttled like the other
    analysts' reviews."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    if not force:
        row = farm.one("SELECT MAX(ts) ts FROM "
                       "packet_counter_reviews")
        if row and row["ts"] and now - float(row["ts"]) \
                < REVIEW_THROTTLE:
            return {"skipped": "packet counter review ran %.0fs "
                               "ago" % (now - float(row["ts"]))}
    out = {}
    for lane in ("kalshi", "polymarket"):
        try:
            out[lane] = review_lane(farm, lane, now)
        except Exception as e:
            out[lane] = {"error": "%s: %s" % (type(e).__name__, e)}
    return out


def analyst_status(farm):
    """Plain lines for the Learning screen's adjustments
    record: which cells stand down, which demand more, and
    which negative records did not hold out-of-sample.
    Read-only, like counter_row."""
    lines = []
    try:
        rows = farm.q("SELECT * FROM packet_counters ORDER BY "
                      "lane, band_lo")
    except Exception:
        return lines
    for r in rows:
        lines.append(
            "Packet counter %s %s-%s (%s): %s -- %s"
            % (r["lane"], r["band_lo"], r["band_hi"],
               r["category"], r["status"], r["plain"] or ""))
    return lines
