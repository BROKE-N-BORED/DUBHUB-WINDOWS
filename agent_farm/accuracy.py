"""Own-past accuracy tracking and band steering (2026-12-18).

Joshua's framing, 2026-12-18 10:21 AM: the goal is NOT "beat
the market" -- it is predicting better than DUBHUB's own
previous trades, per platform, improving round over round.  The
market price stays underneath as the cost/honesty check: what a
pick cost, and whether the model's number added anything over
the price it paid.

Two jobs live here:

* TRACKING -- for every graded model chance (its own settled
  picks first, the graded history pool behind them), keep the
  said-% (model and corrected), the price paid and the outcome,
  in time order, per platform, per price band.  Rolling views
  split the record into its early self and its recent self so
  anyone can read "is it calling better than it used to?"  The
  headline is improvement over its own past, computed in time
  order; nothing is judged on data from after the moment being
  judged (no lookahead).

* STEERING -- the history crew's per-platform, per-band verdict
  on whether the model's gap over the price has EARNED trust in
  that band.  Where its calls in a band have run at or below the
  price they paid (the model added nothing over the price), the
  verdict is "pulled": the corrected chance is pulled to the
  price, the gap is treated as no edge, and the pick record
  says so in plain words.  Where its calls have beaten the
  price over a real graded record, the verdict is "trusted":
  the gap may stand.  Anything thinner is "thin" and changes
  nothing.  Evidence comes from DUBHUB's own graded record --
  its settled picks and, for Kalshi, its graded downloaded
  history against the market's own prices.  The packet
  base-rate tables corroborate a pulled verdict the own
  record already reached (and are named when they do) but
  never steer alone.  The source of every verdict is named.  A verdict is
  recomputed from the graded record at every pick, so a pulled
  band earns its gap back only when new graded chances --
  judged strictly before the pick -- actually beat the price.

Coins have no win-% chances (a coin trade is not a yes/no bet),
so coins tracking is the closed-campaign record in time order:
what each campaign made or lost, early self vs recent self.
Nothing about coins borrows another platform's numbers.

Local DB only.  No provider request is made by this module.
"""
import json
import math
import time

# A band is judged only on evidence at least this deep.  These
# are evidence bars for a verdict, not trade gates: below them
# the existing correction stands untouched and the record says
# the band is too thin to judge.
STEER_MIN_OWN = 8        # own graded picks in the band
STEER_MIN_POOLED = 12    # picks + graded history in the band
STEER_MIN_PACKET = 200   # packet base-rate samples in the cell
# The model's realized win rate in a band, against the average
# price its calls paid there: at or under the price (plus this
# small measurement margin) means the model added nothing over
# the price in that band; above the price by more than the
# trust margin, with a better Brier than the price, earns the
# gap.  Between the margins the band is neither condemned nor
# trusted and the existing correction stands.
PULL_MARGIN = 0.01
TRUST_MARGIN = 0.02


def _num(v):
    try:
        out = float(v)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _exists(farm, table):
    try:
        return bool(farm.q("SELECT name FROM sqlite_master WHERE "
                           "type='table' AND name=?", (table,)))
    except Exception:
        return False


def prob_band(prob):
    """The same 10-point said-% bands learning.py judges by."""
    from .learning import prob_band as _pb
    return _pb(prob)


# ------------------------------------------------------------------
# The graded record, in the pick's own side orientation.
# ------------------------------------------------------------------

def _kalshi_won(farm, row):
    """Did this Kalshi pick's side win its market?  The window's
    real result first; the trade's own pnl only when no window
    result was recorded."""
    if _exists(farm, "kalshi_windows"):
        w = farm.one("SELECT result FROM kalshi_windows WHERE "
                     "ticker=?", (row.get("symbol"),))
        if w and w.get("result") in ("yes", "no"):
            return 1 if w["result"] == row.get("side") else 0
    pnl = _num(row.get("pnl"))
    return 1 if (pnl or 0) > 0 else 0


def _polymarket_won(farm, row):
    """Did this Polymarket pick's side win its market?  Judged
    the same way learning.py grades the lane's signals: the
    signal's outcome name against the market's first outcome,
    turned by the shadow record's graded outcome."""
    sig = None
    if row.get("external_id") and _exists(farm, "polymarket_signals"):
        sig = farm.one("SELECT * FROM polymarket_signals WHERE "
                       "id=?", (row.get("external_id"),))
    if sig is None and _exists(farm, "polymarket_signals"):
        sig = farm.one("SELECT * FROM polymarket_signals WHERE "
                       "market_id=? AND model_prob=? ORDER BY id "
                       "LIMIT 1", (row.get("symbol"),
                                   row.get("model_prob")))
    if sig is not None and _exists(farm, "polymarket_shadow"):
        g = farm.one("SELECT outcome FROM polymarket_shadow WHERE "
                     "market_id=? AND outcome IS NOT NULL ORDER "
                     "BY graded_ts DESC LIMIT 1",
                     (sig.get("market_id"),))
        if g is not None and g.get("outcome") is not None:
            first = None
            if _exists(farm, "polymarket_markets"):
                m = farm.one("SELECT outcomes_json FROM "
                             "polymarket_markets WHERE market_id=?",
                             (sig.get("market_id"),))
                try:
                    parsed = json.loads((m or {}).get(
                        "outcomes_json") or "[]")
                except Exception:
                    parsed = []
                if parsed:
                    first = str(parsed[0])
            if first is not None:
                return 1 if (str(sig.get("outcome")) == first) \
                    == bool(g["outcome"]) else 0
    pnl = _num(row.get("pnl"))
    return 1 if (pnl or 0) > 0 else 0


def own_pick_chances(farm, platform, before=None):
    """DUBHUB's own graded picks for one platform, in time
    order: what the model said, what the correction made it,
    what it paid, and whether its side won.  ``before`` is a
    decision moment: only chances already graded (outcome
    known) strictly before it are evidence -- no lookahead."""
    lanes = ("kalshi", "shadow-kalshi") if platform == "kalshi" \
        else ("polymarket",)
    marks = ",".join("?" * len(lanes))
    sql = ("SELECT * FROM dynamic_picks WHERE lane IN (%s) AND "
           "state='settled' AND model_prob IS NOT NULL AND "
           "outcome_ts IS NOT NULL" % marks)
    args = list(lanes)
    if before is not None:
        sql += " AND outcome_ts<? AND created<?"
        args += [before, before]
    sql += " ORDER BY created, id"
    out = []
    for r in _rows(farm, sql, tuple(args)):
        model = _num(r.get("model_prob"))
        if model is None:
            continue
        won = _kalshi_won(farm, r) if platform == "kalshi" \
            else _polymarket_won(farm, r)
        out.append({
            "platform": platform, "ts": r.get("created"),
            "graded_ts": r.get("outcome_ts"),
            "band": prob_band(model), "model": model,
            "corrected": _num(r.get("calibrated_prob")),
            "price": _num(r.get("price")), "won": won,
            "side": r.get("side"), "pnl": _num(r.get("pnl")),
            "dollars": _num(r.get("dollars")),
            "ref": "pick %s" % r.get("id"), "origin": "own picks"})
    return out


def history_chances(farm, before=None):
    """The graded Kalshi history pool (downloaded settled
    windows the recorder replayed), Up orientation, known
    strictly before ``before``."""
    if not _exists(farm, "kalshi_history_calibration"):
        return []
    sql = ("SELECT predicted_up,outcome_up,ts,outcome_ts,"
           "yes_ask,yes_bid FROM "
           "kalshi_history_calibration WHERE predicted_up IS "
           "NOT NULL AND outcome_ts IS NOT NULL")
    args = []
    if before is not None:
        sql += " AND outcome_ts<=? AND ts<?"
        args += [before, before]
    sql += " ORDER BY ts"
    out = []
    for r in _rows(farm, sql, tuple(args)):
        p = _num(r.get("predicted_up"))
        if p is None:
            continue
        ask = _num(r.get("yes_ask"))
        bid = _num(r.get("yes_bid"))
        out.append({"platform": "kalshi", "ts": r.get("ts"),
                    "graded_ts": r.get("outcome_ts"),
                    "band": prob_band(p),
                    "model": p, "won": 1 if r.get("outcome_up")
                    else 0, "origin": "graded history",
                    # The market's own prices at the same
                    # moment the chance was made: the chance is
                    # paired -- what the model said, what it
                    # would have paid, and what happened.
                    "price": ask,
                    "price_no": (1.0 - bid) if bid is not None
                    else None})
    return out


def _pool_stats(pairs):
    """(n, said_avg, won_rate, brier) for (said, won) pairs."""
    if not pairs:
        return {"n": 0, "said": None, "won_rate": None,
                "brier": None}
    n = len(pairs)
    return {"n": n,
            "said": round(sum(p for p, _w in pairs) / n, 4),
            "won_rate": round(sum(w for _p, w in pairs) / n, 4),
            "brier": round(sum((p - w) ** 2 for p, w in pairs)
                           / n, 4)}


# ------------------------------------------------------------------
# The steering verdict: has the model's gap earned trust here?
# ------------------------------------------------------------------

def _judge_pool(model_pairs, price_pairs):
    """One evidence pool's vote.  model_pairs: (model said, won);
    price_pairs: (price paid/said, won) over the same band.
    Pulled when the model's calls won at or below the rate the
    price already implied and its Brier is no better than the
    price's; trusted when they won clearly above the price's
    rate with a better Brier; otherwise no vote."""
    if not model_pairs or not price_pairs:
        return None
    m = _pool_stats(model_pairs)
    p = _pool_stats(price_pairs)
    if m["won_rate"] <= p["said"] + PULL_MARGIN \
            and m["brier"] >= p["brier"]:
        return ("pulled", m, p)
    if m["won_rate"] > p["said"] + TRUST_MARGIN \
            and m["brier"] < p["brier"]:
        return ("trusted", m, p)
    return None


def band_verdict(farm, platform, band, side="yes", price=None,
                 before=None, own_record_n=None):
    """The history crew's verdict for one platform + said-%
    band, from evidence graded strictly before ``before``.

    One pooled judgment per band: the model side is every
    graded model chance in the band (the platform's own
    settled picks, plus for Kalshi its graded downloaded
    history), judged against the price side (the prices those
    picks paid, plus for Kalshi the market's own snapshot
    prices in the price band).  The pool votes only at its
    evidence depth (STEER_MIN_*).  The packet table can never steer on its own -- the Phase 2
    fits measured the corpus against the price and it did
    not beat it, and everyone else's trades cannot judge
    this model's gap; where an own-evidence pool already
    votes "pulled", an agreeing packet cell joins as a named
    corroborating source.  "pulled" and "trusted" votes
    together are "contested" and change nothing."""
    side = "no" if str(side or "yes").lower() == "no" else "yes"
    votes = []   # (vote, source_name, n, model_stats, price_stats)

    own = [c for c in own_pick_chances(farm, platform, before)
           if c["band"] == band
           and (c.get("side") or "yes") == side]
    # One pooled, PAIRED judgment per band: every evidence item
    # is a single graded chance carrying what the model said,
    # the price that chance faced, and what happened -- the
    # platform's own settled picks plus, for Kalshi, its graded
    # downloaded history (whose rows record the ask beside the
    # model's call).  Model and price are scored on the SAME
    # chances; comparing scores across different chance sets
    # would prove nothing.
    paired = [(c["model"], c.get("price"), c["won"])
              for c in own]
    sources = ["own record"] if own else []
    floor = STEER_MIN_OWN
    if platform == "kalshi":
        hist = [c for c in history_chances(farm, before)
                if prob_band((1.0 - c["model"]) if side == "no"
                             else c["model"]) == band]
        for c in hist:
            if side == "no":
                p = c.get("price_no")
                if p is None and c.get("price") is not None:
                    p = 1.0 - c["price"]
                paired.append((1.0 - c["model"], p,
                               1 - int(c["won"])))
            else:
                paired.append((c["model"], c.get("price"),
                               c["won"]))
        if hist:
            sources.append("graded history")
        floor = STEER_MIN_POOLED
    paired = [t for t in paired if t[1] is not None]
    if len(paired) >= floor:
        v = _judge_pool([(m, w) for m, _p, w in paired],
                        [(p, w) for _m, p, w in paired])
        if v:
            votes.append((v[0], " + ".join(sources),
                          len(paired), v[1], v[2]))

    packet = None
    packet_vote = None
    # The packet cell never vetoes on its own: the Phase 2 fits
    # measured the corpus against the price and it did not
    # beat it, and a corpus of everyone else's trades says
    # nothing about THIS model's calls in a band.  Where an
    # own-evidence pool (own picks / graded history) reaches a
    # verdict, an agreeing packet cell joins as a named
    # corroborating source; alone it changes nothing.
    if price is not None and platform in ("kalshi", "polymarket"):
        try:
            from . import packets
            packet = packets.base_rate(farm, platform, price)
        except Exception:
            packet = None
    if packet and (packet.get("n") or 0) >= STEER_MIN_PACKET \
            and packet.get("price_mean") is not None:
        rate = float(packet["rate"])
        pmean = float(packet["price_mean"])
        if rate <= pmean + PULL_MARGIN:
            packet_vote = ("pulled", "packet table",
                           int(packet["n"]),
                           {"won_rate": round(rate, 4)},
                           {"said": round(pmean, 4)})

    if not votes:
        return {"verdict": "thin", "band": band, "n": 0,
                "sources": [],
                "plain": "Too few graded chances in the %s band "
                         "to judge the model's gap there yet."
                         % band}
    pulled = [v for v in votes if v[0] == "pulled"]
    trusted = [v for v in votes if v[0] == "trusted"
               and v[1] != "packet table"]
    if pulled and trusted:
        return {"verdict": "contested", "band": band,
                "n": sum(v[2] for v in votes),
                "sources": sorted({v[1] for v in votes}),
                "plain": "The graded record disagrees with "
                         "itself in the %s band, so the model's "
                         "gap there is neither trusted nor pulled."
                         % band}
    chosen = pulled or trusted
    if not chosen:
        return {"verdict": "thin", "band": band, "n": 0,
                "sources": [],
                "plain": "Too few graded chances in the %s band "
                         "to judge the model's gap there yet."
                         % band}
    kind = chosen[0][0]
    if kind == "pulled" and packet_vote is not None:
        # An agreeing packet cell corroborates a pulled verdict
        # the own record already reached; it is named as a
        # source and its samples join the count.
        chosen = chosen + [packet_vote]
        votes = votes + [packet_vote]
    n = sum(v[2] for v in chosen)
    sources = sorted({v[1] for v in chosen})
    source_text = " + ".join(sources)
    if kind == "pulled":
        plain = ("Model pulled to price: in the %s band its "
                 "calls have run at/below the price over %s "
                 "graded chances (%s)."
                 % (band, format(n, ","), source_text))
    else:
        plain = ("Model's gap kept: in the %s band its calls "
                 "have beaten the price over %s graded chances "
                 "(%s)." % (band, format(n, ","), source_text))
    return {"verdict": kind, "band": band, "n": n,
            "sources": sources,
            "pools": [{"vote": v[0], "source": v[1], "n": v[2],
                       "model": v[3], "price": v[4]}
                      for v in votes],
            "plain": plain}


# ------------------------------------------------------------------
# Tracking: is it calling better than its own past?
# ------------------------------------------------------------------

def _segment(pairs_model, pairs_corrected, pairs_price):
    out = {"n": len(pairs_model)}
    out["model"] = _pool_stats(pairs_model)
    out["corrected"] = _pool_stats(pairs_corrected)
    out["price"] = _pool_stats(pairs_price)
    return out


def binary_tracking(farm, platform, now=None):
    """One binary platform's own-past record: every graded own
    chance in time order, split early self vs recent self, plus
    per-band rows.  The headline compares the recent self's
    Brier (model and corrected) against the early self's; the
    market price's Brier over the same chances rides underneath
    as the cost/honesty check."""
    now = time.time() if now is None else now
    chances = own_pick_chances(farm, platform, before=now)
    hist = history_chances(farm, before=now) \
        if platform == "kalshi" else []
    # The tracking record is the program's whole graded memory
    # for the lane: its own picks first (they are the trades
    # being judged), the graded history pool behind them.  Both
    # are the lane's own record; the split is named per row.
    all_chances = []
    for c in chances:
        all_chances.append(dict(c, pool="own picks"))
    seen = {(c["ts"], c["model"]) for c in all_chances}
    for c in hist:
        if (c["ts"], c["model"]) in seen:
            continue
        all_chances.append(dict(c, pool="graded history",
                                corrected=None, price=None,
                                side="yes"))
    all_chances.sort(key=lambda c: (c["ts"] or 0))
    n = len(all_chances)

    def pairs(rows, key):
        return [(c[key], c["won"]) for c in rows
                if c.get(key) is not None]

    bands = {}
    for c in all_chances:
        b = bands.setdefault(c["band"], [])
        b.append(c)
    band_rows = []
    for band, rows in sorted(bands.items()):
        if len(rows) < 5:
            continue
        m = _pool_stats(pairs(rows, "model"))
        band_rows.append({"band": band, "n": len(rows),
                          "said": m["said"], "won_rate": m["won_rate"],
                          "brier": m["brier"]})
    out = {"platform": platform, "n": n,
           "own_n": len(chances), "history_n": len(hist),
           "bands": band_rows, "early": None, "recent": None,
           "trend": "too few"}
    if n >= 10:
        half = n // 2
        early, recent = all_chances[:half], all_chances[half:]
        out["early"] = _segment(pairs(early, "model"),
                                pairs(early, "corrected"),
                                pairs(early, "price"))
        out["recent"] = _segment(pairs(recent, "model"),
                                 pairs(recent, "corrected"),
                                 pairs(recent, "price"))
        eb = out["early"]["model"]["brier"]
        rb = out["recent"]["model"]["brier"]
        if eb is not None and rb is not None:
            out["trend"] = ("better" if rb < eb - 0.005 else
                            "worse" if rb > eb + 0.005 else "same")
    return out


def coins_tracking(farm, now=None):
    """Coins own-past record: closed campaigns in time order,
    what each made on the money it started with, early self vs
    recent self.  No win-% is invented for a lane that has no
    win-% chances."""
    now = time.time() if now is None else now
    rows = []
    if _exists(farm, "spot_campaigns"):
        for r in _rows(farm, "SELECT * FROM spot_campaigns WHERE "
                             "state='CLOSED' AND started IS NOT "
                             "NULL AND started<=? ORDER BY started",
                       (now,)):
            start = _num(r.get("start_money"))
            realized = _num(r.get("realized"))
            if not start:
                continue
            rows.append({"ts": r.get("started"),
                         "product": r.get("product"),
                         "strategy": r.get("strategy"),
                         "ret": realized / start
                         if realized is not None else None,
                         "pnl": realized})
    out = {"platform": "coins", "n": len(rows), "rows": rows,
           "early": None, "recent": None, "trend": "too few"}
    if len(rows) >= 4:
        half = len(rows) // 2
        def avg(seg):
            vals = [r["ret"] for r in seg if r["ret"] is not None]
            return round(sum(vals) / len(vals), 4) if vals else None
        out["early"] = {"n": half, "avg_ret": avg(rows[:half])}
        out["recent"] = {"n": len(rows) - half,
                         "avg_ret": avg(rows[half:])}
        e, r = out["early"]["avg_ret"], out["recent"]["avg_ret"]
        if e is not None and r is not None:
            out["trend"] = ("better" if r > e + 0.002 else
                            "worse" if r < e - 0.002 else "same")
    return out


def tracking(farm, platform, now=None):
    if platform == "coins":
        return coins_tracking(farm, now)
    return binary_tracking(farm, platform, now)


def _pct(v):
    return "—" if v is None else "%.0f%%" % (100 * v)


def _brier(v):
    return "—" if v is None else "%.3f" % v


def tracking_cards(farm, now=None):
    """One plain card per platform: is it predicting better
    than its own previous trades?  Verdict first, then the
    early-vs-recent numbers, with the market price's score on
    the same chances underneath as the honesty check."""
    now = time.time() if now is None else now
    cards = []
    for platform, label in (("kalshi", "Kalshi"),
                            ("polymarket", "Polymarket")):
        t = tracking(farm, platform, now)
        lines = []
        if not t["n"]:
            cards.append({"lane": platform, "label": label,
                          "verdict": "Not proven yet — no graded "
                                     "chances of its own",
                          "lines": ["No graded chances yet: there "
                                    "is no own past to beat."]})
            continue
        lines.append("%s graded chances of its own (%s own "
                     "picks, %s graded history)"
                     % (format(t["n"], ","),
                        format(t["own_n"], ","),
                        format(t["history_n"], ","))
                     if platform == "kalshi" else
                     "%s graded chances of its own"
                     % format(t["n"], ","))
        e, r = t.get("early"), t.get("recent")
        if e and r:
            lines.append("Early self: said %s, won %s · miss %s"
                         % (_pct(e["model"]["said"]),
                            _pct(e["model"]["won_rate"]),
                            _brier(e["model"]["brier"])))
            lines.append("Recent self: said %s, won %s · miss %s"
                         % (_pct(r["model"]["said"]),
                            _pct(r["model"]["won_rate"]),
                            _brier(r["model"]["brier"])))
            if r["price"]["n"]:
                lines.append("Honesty check — prices paid score "
                             "miss %s (recent)"
                             % _brier(r["price"]["brier"]))
            verdict = {"better": "Calling better than its own "
                                 "past",
                       "worse": "Calling worse than its own past",
                       "same": "About the same as its own past",
                       "too few": "Not proven yet"}[t["trend"]]
        else:
            verdict = "Not proven yet — too few to split"
            lines.append("Too few graded chances to split early "
                         "from recent yet.")
        cards.append({"lane": platform, "label": label,
                      "verdict": verdict, "lines": lines[:5],
                      "trend": t["trend"], "n": t["n"]})
    t = coins_tracking(farm, now)
    lines = []
    if not t["n"]:
        lines.append("No closed coin campaign yet: there is no "
                     "own past to beat.")
        verdict = "Not proven yet — no closed campaigns"
    else:
        lines.append("%d closed campaigns of its own" % t["n"])
        e, r = t.get("early"), t.get("recent")
        if e and r:
            lines.append("Early self: %+.1f%% a campaign on "
                         "average" % (100 * (e["avg_ret"] or 0)))
            lines.append("Recent self: %+.1f%% a campaign on "
                         "average" % (100 * (r["avg_ret"] or 0)))
            verdict = {"better": "Recent campaigns beat its "
                                 "early ones",
                       "worse": "Recent campaigns are worse than "
                                "its early ones",
                       "same": "About the same as its own past",
                       "too few": "Not proven yet"}[t["trend"]]
        else:
            verdict = "Not proven yet — too few to split"
            lines.append("Too few closed campaigns to split "
                         "early from recent yet.")
        lines.append("No win-% for coins — campaigns tracked "
                     "instead.")
    cards.append({"lane": "coins", "label": "Coins",
                  "verdict": verdict, "lines": lines[:5],
                  "trend": t["trend"], "n": t["n"]})
    return cards


def results_since(farm, platform, since_ts, now=None):
    """What the graded record shows for one platform since a
    change (a learning review's moment): chances graded after
    it, what the model said vs what won, and the price's score
    on the same chances.  For the learning map's pattern nodes:
    a change is only as good as what happened after it."""
    now = time.time() if now is None else now
    if platform == "coins":
        t = coins_tracking(farm, now)
        rows = [r for r in t["rows"] if (r["ts"] or 0) > since_ts]
        if not rows:
            return "Since this change: no coin campaign has " \
                   "closed yet."
        net = sum((r["pnl"] or 0) for r in rows)
        return ("Since this change: %d coin campaign%s closed, "
                "%s net." % (len(rows), "" if len(rows) == 1
                             else "s",
                             "%+.2f" % net))
    chances = [c for c in own_pick_chances(farm, platform, now)
               if (c["graded_ts"] or 0) > since_ts]
    if platform == "kalshi":
        chances += [{"model": c["model"], "won": c["won"],
                     "price": None, "corrected": None}
                    for c in history_chances(farm, before=now)
                    if (c["graded_ts"] or 0) > since_ts]
    if not chances:
        return "Since this change: no new graded chances yet."
    m = _pool_stats([(c["model"], c["won"]) for c in chances])
    priced = [(c["price"], c["won"]) for c in chances
              if c.get("price") is not None]
    text = ("Since this change: %s graded chances — model said "
            "%s, won %s (miss %s)"
            % (format(len(chances), ","), _pct(m["said"]),
               _pct(m["won_rate"]), _brier(m["brier"])))
    if priced:
        p = _pool_stats(priced)
        text += "; the prices paid score miss %s" % _brier(p["brier"])
    return text + "."


# ------------------------------------------------------------------
# Before/after measurement: what steering would have changed.
# ------------------------------------------------------------------

def _shape(picks):
    wins = [p for p in picks if (p["pnl"] or 0) > 0]
    losses = [p for p in picks if (p["pnl"] or 0) < 0]
    return {"n": len(picks), "wins": len(wins),
            "losses": len(losses),
            "win_avg": round(sum(p["pnl"] for p in wins)
                             / len(wins), 2) if wins else 0.0,
            "loss_avg": round(sum(p["pnl"] for p in losses)
                              / len(losses), 2) if losses else 0.0,
            "ratio": round(len(losses) / len(wins), 2)
                     if wins else None,
            "net": round(sum((p["pnl"] or 0) for p in picks), 2)}


def steering_replay(farm, now=None):
    """Replay the finished binary record in time order: for
    each finished pick, judge its band ONLY on chances graded
    before that pick was decided, and ask whether the steering
    verdict would have pulled its chance to the price (gap =
    no edge, so the pick is not taken).  The counterfactual
    shape is the same record minus the pulled picks.

    This is a measurement on recorded data, not a promise: it
    cannot know what the freed money would have done instead,
    and it says so."""
    now = time.time() if now is None else now
    out = {"label": "Measurement on the recorded record only -- "
                    "what steering would have changed in the "
                    "picks already graded, not a promise about "
                    "future picks.",
           "platforms": {}}
    for platform in ("kalshi", "polymarket"):
        lanes = ("kalshi", "shadow-kalshi") \
            if platform == "kalshi" else ("polymarket",)
        marks = ",".join("?" * len(lanes))
        rows = _rows(
            farm, "SELECT * FROM dynamic_picks WHERE lane IN "
                  "(%s) AND state='settled' AND model_prob IS "
                  "NOT NULL AND pnl IS NOT NULL ORDER BY "
                  "created, id" % marks, lanes)
        judged = []
        hist_ts = []
        if platform == "kalshi":
            hist_ts = sorted(c.get("graded_ts") or 0
                             for c in history_chances(farm, None))
        import bisect
        for i, r in enumerate(rows):
            own_n = i + bisect.bisect_left(
                hist_ts, r.get("created") or 0)
            verdict = band_verdict(
                farm, platform, prob_band(r.get("model_prob")),
                side=r.get("side") or "yes",
                price=_num(r.get("price")), before=r.get("created"),
                own_record_n=own_n)
            judged.append({"id": r.get("id"),
                           "created": r.get("created"),
                           "pnl": _num(r.get("pnl")),
                           "band": prob_band(r.get("model_prob")),
                           "verdict": verdict.get("verdict"),
                           "sources": verdict.get("sources")})
        pulled = [j for j in judged if j["verdict"] == "pulled"]
        kept = [j for j in judged if j["verdict"] != "pulled"]
        out["platforms"][platform] = {
            "judged": len(judged), "pulled": len(pulled),
            "kept": len(kept),
            "pulled_ids": [j["id"] for j in pulled],
            "actual": _shape(judged),
            "steered": _shape(kept),
            "rows": judged}
    return out
