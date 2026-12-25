"""The learning map as a graph, built only from records.

v2.4.0 (Joshua's spec, restated 2026-12-18): the Learning
screen IS this map.  Per platform (Kalshi / Polymarket /
Coins) it shows the data sources learning reads, the analysts
that judge them, the corrections those analysts recorded --
learning adjustments AND the new allocation adjustments --
and the picks each correction actually touched.

Edges exist only where a recorded influence exists:

* source -> analyst: the analyst's own recorded work reads
  that source (the learning cycle's outcome record; the
  steering verdict's own graded chances, plus the data
  packets when a platform's packet cells reach the recorded
  corroboration threshold in accuracy.py; the allocation
  analyst's settled-pick record).
* analyst -> adjustment: the adjustment row was written by
  that analyst's subsystem (learning_adjustments and review
  probes by the learning cycle; allocation_adjustments by
  the allocation analyst).
* adjustment -> pick: the pick's own saved numbers carry
  that adjustment -- for a learning adjustment, the pick was
  created inside the adjustment's active window for its
  variant/band and its saved learning reason names the
  adjustment's reason or its saved factor/extra-edge equals
  the adjustment's values; for an allocation adjustment, the
  pick's saved sizing carries the platform's allocation
  parameters with this adjustment's after-value for its
  parameter, inside the window before the next adjustment
  to that parameter.

An adjustment that touched nothing draws no line and says so
in its detail.  Pulses on the screen are driven by the
``events`` list built here from the same records (a review
completed, an adjustment applied, a pick graded) -- never by
a timer choosing what looks alive.
"""
import json
import time

from .money import PLATFORMS, platform_of_lane

_LABELS = {"kalshi": "Kalshi", "polymarket": "Polymarket",
           "coins": "Coins"}
_LANES = {"kalshi": ("kalshi", "shadow-kalshi"),
          "polymarket": ("polymarket",),
          "coins": ("coins", "shadow-coins")}
_MAX_ADJ = 8
_MAX_PICKS = 6
_FEED_TABLES = {
    "kalshi": (("kalshi_windows", "recorded windows"),
               ("kalshi_snapshots", "recorded prices")),
    "polymarket": (("polymarket_markets", "recorded markets"),
                   ("polymarket_snapshots", "recorded prices")),
    "coins": (("spot_scans", "coin scans"),
              ("spot_campaigns", "coin campaigns")),
}


def _tables(db):
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(db, tables, sql, args=()):
    if not tables:
        return []
    try:
        cur = db.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception:
        return []


def _count(db, tables, table, where="", args=()):
    if table not in tables:
        return 0
    r = _rows(db, tables, "SELECT COUNT(*) c FROM %s %s"
              % (table, where), args)
    return int((r[0] or {}).get("c") or 0) if r else 0


def _json(text, fallback=None):
    try:
        out = json.loads(text or "")
        return out if out is not None else fallback
    except Exception:
        return fallback


def _close(a, b, tol=0.0011):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def _variant_platform(farm, variant_id, band_key):
    db = farm.db
    tables = _tables(db)
    if "strategy_registry" in tables:
        r = _rows(db, tables, "SELECT lane FROM strategy_registry "
                  "WHERE variant_id=?", (str(variant_id),))
        if r and r[0].get("lane"):
            return platform_of_lane(r[0]["lane"])
    if "learning_outcomes" in tables:
        r = _rows(db, tables, "SELECT lane, COUNT(*) c FROM "
                  "learning_outcomes WHERE variant_id=? "
                  "GROUP BY lane ORDER BY c DESC LIMIT 1",
                  (str(variant_id),))
        if r and r[0].get("lane"):
            return platform_of_lane(r[0]["lane"])
    text = ("%s %s" % (variant_id, band_key)).lower()
    for p in PLATFORMS:
        if p in text or (p == "coins" and "coin" in text):
            return p
    return None


def _settled_since_net(farm, platform, since_ts):
    db = farm.db
    tables = _tables(db)
    lanes = _LANES[platform]
    marks = ",".join("?" * len(lanes))
    r = _rows(db, tables, "SELECT COUNT(*) n, "
              "COALESCE(SUM(pnl),0) net FROM dynamic_picks "
              "WHERE lane IN (%s) AND state IN ('settled',"
              "'closed') AND outcome_ts>?" % marks,
              lanes + (since_ts,))
    if not r:
        return 0, 0.0
    return int(r[0].get("n") or 0), float(r[0].get("net") or 0)


def _results_since_text(farm, platform, since_ts, now):
    parts = []
    try:
        from .accuracy import results_since
        text = results_since(farm, platform, since_ts, now)
        if text:
            parts.append(text)
    except Exception:
        pass
    n, net = _settled_since_net(farm, platform, since_ts)
    if n:
        parts.append("%d pick(s) settled since, net $%+.2f."
                     % (n, net))
    elif not parts:
        parts.append("No pick has settled since this change.")
    return " ".join(parts)


def _pick_numbers(row):
    n = _json(row.get("numbers"), {}) or {}
    own = n.get("own_settings") or {}
    sizing = own.get("sizing") or n.get("sizing") or {}
    return n, own, sizing


def _standing_text(label, t):
    """The beating-its-own-past verdict in plain words, from
    accuracy.tracking's early-vs-recent record."""
    if not t:
        return ("Not enough graded picks yet to say whether %s "
                "is beating its own past." % label)
    if t.get("early") is None or t.get("recent") is None:
        return ("Not enough graded picks yet to say whether %s "
                "is beating its own past (%s graded so far)."
                % (label, format(int(t.get("n") or 0), ",")))
    trend = t.get("trend")
    if "avg_ret" in (t.get("early") or {}):
        # Coins: closed campaigns, return on their start money.
        e = t["early"].get("avg_ret")
        r = t["recent"].get("avg_ret")
        head = {"better": "Getting better than its own past.",
                "worse": "Doing worse than its own past.",
                "same": "About the same as its own past."}.get(
                    trend, "Not enough graded picks yet.")
        return ("%s Recent closed campaigns made %s on their "
                "start money on average; the early ones made %s."
                % (head,
                   "—" if r is None else "%+.1f%%" % (100 * r),
                   "—" if e is None else "%+.1f%%" % (100 * e)))
    e = (t["early"].get("model") or {})
    r = (t["recent"].get("model") or {})

    def said_won(seg):
        if seg.get("said") is None:
            return "—"
        return "said %.0f%%, won %.0f%%" % (
            100 * seg["said"], 100 * (seg.get("won_rate") or 0))

    head = {"better": "Calling it better than its own past.",
            "worse": "Calling it worse than its own past.",
            "same": "Calling it about the same as its own "
                    "past."}.get(
                        trend,
                        "Not enough graded picks yet to say.")
    return ("%s Recent picks: %s. Early picks: %s."
            % (head, said_won(r), said_won(e)))


def build_overview(farm, now=None):
    """The Learning screen's opening view, in plain words: one
    entry per platform with the three things a person needs --
    whether its picks are getting better than its own previous
    ones, what changed lately (the analysts' own recorded
    changes), and the values its workers are using now.  No
    scores, no internals: those live in the Details view.  Every
    line is read off the same records the map is built from."""
    now = time.time() if now is None else now
    db = farm.db
    tables = _tables(db)
    out = {"platforms": {}, "ts": now}
    alloc_adj = _rows(db, tables, "SELECT * FROM "
                      "allocation_adjustments ORDER BY id DESC") \
        if "allocation_adjustments" in tables else []
    learn_adj = _rows(db, tables, "SELECT * FROM "
                      "learning_adjustments ORDER BY id DESC") \
        if "learning_adjustments" in tables else []
    for platform in PLATFORMS:
        label = _LABELS[platform]
        entry = {"label": label, "standing": "",
                 "changed": [], "values": []}
        # -- getting better than its own past? ------------------
        # Plain words only: what it said vs what won, early
        # record against recent.  The score behind the verdict
        # (the miss measure) is Details-view material and never
        # appears on this screen.
        try:
            from .accuracy import tracking
            t = tracking(farm, platform, now) or {}
        except Exception:
            t = {}
        entry["standing"] = _standing_text(label, t)
        # -- what changed lately --------------------------------
        changes = []
        for r in alloc_adj:
            if r.get("platform") == platform:
                # Plain words first: the analyst's own recorded
                # reason IS the explanation; the parameter name
                # and its numbers are Details-view material.
                reason = (r.get("reason") or "").strip()
                if reason:
                    text = reason
                else:
                    text = ("Allocation change: %s moved %s -> %s"
                            % (r.get("param"), r.get("before_value"),
                               r.get("after_value")))
                if len(text) > 170:
                    text = text[:167].rstrip() + "…"
                changes.append((float(r.get("ts") or 0), text))
        for r in learn_adj:
            if _variant_platform(farm, r.get("variant_id"),
                                 r.get("band_key")) == platform:
                text = ("Learning correction (%s, %s) — %s"
                        % (r.get("kind") or "change",
                           r.get("band_key") or "",
                           (r.get("reason") or "")
                           .split(". ")[0]))
                if len(text) > 170:
                    text = text[:167].rstrip() + "…"
                changes.append((float(r.get("created") or 0), text))
        changes.sort(key=lambda x: -x[0])
        entry["changed"] = [text for _ts, text in changes[:3]]
        if not entry["changed"]:
            entry["changed"] = [
                "No recorded change yet — the analysts have not "
                "moved anything for %s." % label]
        # -- the values its workers are using now ---------------
        values = []
        try:
            from . import allocation
            params = allocation.params_for(farm, platform, now)
            values.append(
                "Sizes: Kelly %.2f · at most %.0f%% of %s's own "
                "money on one pick · %.0f%% across one event"
                % (params["kelly_fraction"],
                   100 * params["max_risk_fraction"], label,
                   100 * params["group_fraction"]))
        except Exception:
            pass
        try:
            from .money import chosen_vault_pct
            pct = chosen_vault_pct(farm, platform)
            if pct:
                values.append(
                    "Set-aside: %.4g%% of every win moves to "
                    "%s's set-aside on its own." % (pct, label))
        except Exception:
            pass
        counters = 0
        if "packet_counters" in tables:
            counters = _count(
                db, tables, "packet_counters",
                "WHERE lane=? AND status='proven'", (platform,))
        if counters:
            values.append(
                "Packet counters in force: %d proven on the "
                "record." % counters)
        if platform == "coins":
            # The campaign family's stand-down, in plain
            # words, read off the same proof records the
            # opening path consults (family_evidence.py).
            # It shows only while the record stands the
            # family down; when newer evidence lifts it,
            # the line is gone because the record says so.
            try:
                from . import family_evidence
                fam = family_evidence.family_status(farm)
            except Exception:
                fam = None
            if fam and fam.get("plain"):
                values.append(fam["plain"])
        graded = _count(db, tables, "dynamic_picks",
                        "WHERE lane IN (%s) AND state IN "
                        "('settled','closed')"
                        % ",".join("?" * len(_LANES[platform])),
                        _LANES[platform])
        values.append("%s graded picks on its own record."
                      % format(graded, ","))
        entry["values"] = values
        out["platforms"][platform] = entry
    return out


def build_map(farm, now=None):
    """The learning graph from the records.  Returns
    {"platforms": {platform: {"nodes": [...], "edges":
    [[from_id, to_id], ...]}}, "events": [...], "ts": now}.
    Every node carries id, kind, platform, title, sub, detail
    and ts; the screens render exactly this, nothing else."""
    now = time.time() if now is None else now
    db = farm.db
    tables = _tables(db)
    graph = {"platforms": {}, "events": [], "ts": now}
    events = []

    # ---- recorded products shared by the builders below ----
    reviews = _rows(db, tables, "SELECT * FROM learning_reviews "
                    "ORDER BY id DESC LIMIT 6") \
        if "learning_reviews" in tables else []
    latest_review = reviews[0] if reviews else None
    review_sources = set()
    if latest_review:
        for s in _json(latest_review.get("sources"), []) or []:
            if isinstance(s, dict):
                review_sources.add(str(s.get("name") or ""))
    try:
        from .accuracy import STEER_MIN_PACKET
    except Exception:
        STEER_MIN_PACKET = 200

    # Recent picks per platform, parsed once: the pool the
    # adjustment->pick edges are proved against.
    pick_rows = _rows(db, tables, "SELECT id, lane, symbol, "
                      "state, price, dollars, pnl, created, "
                      "outcome_ts, numbers FROM dynamic_picks "
                      "ORDER BY id DESC LIMIT 600") \
        if "dynamic_picks" in tables else []
    picks_by_platform = {p: [] for p in PLATFORMS}
    for r in pick_rows:
        p = platform_of_lane(r.get("lane"))
        if p in picks_by_platform:
            n, own, sizing = _pick_numbers(r)
            picks_by_platform[p].append((r, n, own, sizing))

    learn_adj = _rows(db, tables, "SELECT * FROM "
                      "learning_adjustments ORDER BY id DESC") \
        if "learning_adjustments" in tables else []
    alloc_adj = _rows(db, tables, "SELECT * FROM "
                      "allocation_adjustments ORDER BY id DESC") \
        if "allocation_adjustments" in tables else []
    alloc_reviews = _rows(db, tables, "SELECT * FROM "
                          "allocation_reviews ORDER BY id DESC") \
        if "allocation_reviews" in tables else []

    for platform in PLATFORMS:
        label = _LABELS[platform]
        lanes = _LANES[platform]
        nodes, edges = [], []
        def node(kind, nid, title, sub, detail, ts=None):
            nodes.append({"id": nid, "kind": kind,
                          "platform": platform, "title": title,
                          "sub": sub, "detail": detail, "ts": ts})
            return nid

        # ---------- sources ----------
        feed_count = sum(_count(db, tables, t)
                         for t, _ in _FEED_TABLES[platform])
        feed_names = ", ".join(nm for t, nm in
                               _FEED_TABLES[platform]
                               if t in tables) or "no feed tables yet"
        src_feed = node(
            "source", "src:%s:feed" % platform, "Live feed",
            "%s records saved" % format(feed_count, ","),
            "Source: the %s feed DUBHUB records for %s -- %s, "
            "%s records saved. Analysts read what is recorded "
            "here before they judge anything."
            % (label, label, feed_names, format(feed_count, ",")))
        marks = ",".join("?" * len(lanes))
        graded = _count(db, tables, "dynamic_picks",
                        "WHERE lane IN (%s) AND state IN "
                        "('settled','closed')" % marks, lanes)
        outcomes = 0
        if "learning_outcomes" in tables:
            outcomes = _count(db, tables, "learning_outcomes",
                              "WHERE lane IN (%s)" % marks, lanes)
        src_record = node(
            "source", "src:%s:record" % platform,
            "Own graded record",
            "%s graded picks" % format(graded, ","),
            "Source: %s's own finished picks, graded against "
            "what really happened -- %s graded picks, %s graded "
            "outcome rows. This is the record every correction "
            "for %s is judged against, and the record its "
            "results-since numbers come from."
            % (label, format(graded, ","), format(outcomes, ","),
               label))
        packets = 0
        if "base_rates" in tables:
            packets = _count(db, tables, "base_rates",
                             "WHERE platform=?", (platform,))
            if platform == "coins":
                packets += _count(db, tables, "coin_reference")
        src_packets = node(
            "source", "src:%s:packets" % platform, "Data packets",
            "%s base-rate cells" % format(packets, ","),
            "Source: the real-history data packets for %s -- "
            "%s base-rate cells built from recorded history. "
            "Packets can back up a verdict the platform's own "
            "record already reached; under the recorded rule "
            "they never steer on their own."
            % (label, format(packets, ",")))

        # ---------- analysts ----------
        learn_detail = ("Analyst: the learning cycle for %s. "
                        "It reviews the graded record and the "
                        "recorded data, and writes bounded "
                        "corrections (bench, shrink, extra edge) "
                        "per strategy band." % label)
        if latest_review and latest_review.get("plain"):
            learn_detail += ("\nNewest review: %s"
                             % latest_review["plain"])
        an_learn = node(
            "analyst", "an:%s:learning" % platform,
            "Learning analyst",
            "reviews the record, writes corrections",
            learn_detail,
            (latest_review or {}).get("ts"))
        track_line = ""
        try:
            from .accuracy import tracking
            t = tracking(farm, platform, now)
            track_line = t.get("plain") or t.get("verdict") or ""
        except Exception:
            track_line = ""
        steer_detail = ("Analyst: %s's own-past tracking. It "
                        "grades what %s's model said against "
                        "what won, early record vs recent, and "
                        "pulls a band's corrected chance to the "
                        "price paid when its own calls ran at or "
                        "below that price."
                        % (label, label))
        if track_line:
            steer_detail += "\nStanding now: %s" % track_line
        an_steer = node(
            "analyst", "an:%s:steering" % platform,
            "Prediction analyst", "own past vs its new calls",
            steer_detail)
        alloc_line = ""
        params_line = ""
        try:
            from . import allocation
            params = allocation.params_for(farm, platform, now)
            params_line = ("Parameters in force: Kelly %.3f, "
                           "per-trade bound %.1f%% of %s's own "
                           "balance, event-group bound %.1f%%, "
                           "share weight %.2f (version %s)."
                           % (params["kelly_fraction"],
                              100 * params["max_risk_fraction"],
                              label,
                              100 * params["group_fraction"],
                              params["share_weight"],
                              params.get("version")))
            for line in allocation.analyst_status(farm, now):
                if line.lower().startswith(label.lower()):
                    alloc_line = line
                    break
        except Exception:
            params_line = ""
        alloc_detail = ("Analyst: %s's allocation analyst. It "
                        "reviews how the sizes it allowed "
                        "actually did after fees and moves %s's "
                        "sizing parameters -- never picks, never "
                        "other platforms." % (label, label))
        if params_line:
            alloc_detail += "\n" + params_line
        if alloc_line:
            alloc_detail += "\n" + alloc_line
        an_alloc = node(
            "analyst", "an:%s:allocation" % platform,
            "Allocation analyst",
            "learns the sizes from results", alloc_detail)

        # source -> analyst edges, per the recorded rules in
        # this module's docstring.
        edges.append([src_record, an_learn])
        feed_hit = any(name and any(
            key in name.lower() for key in
            {"kalshi": ("kalshi",), "polymarket": ("polymarket",),
             "coins": ("coin", "spot")}[platform])
            for name in review_sources)
        if feed_hit:
            edges.append([src_feed, an_learn])
        packet_named = False
        if graded:
            edges.append([src_record, an_steer])
        if packets >= STEER_MIN_PACKET:
            edges.append([src_packets, an_steer])
            packet_named = True
        if graded or alloc_reviews:
            edges.append([src_record, an_alloc])

        # ---------- adjustments ----------
        touched_pick_ids = {}
        def register_touch(adj_id, pick):
            touched_pick_ids.setdefault(adj_id, [])
            if pick["id"] not in touched_pick_ids[adj_id]:
                touched_pick_ids[adj_id].append(pick["id"])

        adj_nodes = []  # (adj_id, created_ts, kind_tag)
        mine = []
        for r in learn_adj:
            if _variant_platform(farm, r.get("variant_id"),
                                 r.get("band_key")) == platform:
                mine.append(r)
        mine = mine[:_MAX_ADJ]
        priors = {}
        for r in learn_adj:
            priors.setdefault(
                (r.get("variant_id"), r.get("band_key")), []
            ).append(r)
        for r in mine:
            created = float(r.get("created") or 0)
            nxt = min([float(x.get("created") or now + 1)
                       for x in priors.get(
                           (r.get("variant_id"), r.get("band_key")),
                           []) if float(x.get("created") or 0)
                       > created] or [now + 1])
            prior = None
            for x in priors.get((r.get("variant_id"),
                                 r.get("band_key")), []):
                if (x.get("version") or 0) == (r.get("version")
                                               or 1) - 1:
                    prior = x
                    break
            ev = _json(r.get("evidence"), {}) or {}
            changed = []
            if prior:
                changed.append("size factor %s -> %s"
                               % (prior.get("size_factor"),
                                  r.get("size_factor")))
                changed.append("extra edge %s -> %s"
                               % (prior.get("extra_edge"),
                                  r.get("extra_edge")))
            else:
                changed.append("first recorded change for this "
                               "band: kind %s, size factor %s, "
                               "extra edge %s"
                               % (r.get("kind"),
                                  r.get("size_factor"),
                                  r.get("extra_edge")))
            touched = []
            for prow, n, own, sizing in picks_by_platform[platform]:
                if not (created <= float(prow.get("created")
                                         or 0) < nxt):
                    continue
                reason_text = str(own.get("why")
                                  or sizing.get("why") or "")
                factor = own.get("learning_factor",
                                 sizing.get("learning_factor"))
                extra = own.get("learning_extra_edge",
                                sizing.get("learning_extra_edge"))
                named = bool(r.get("reason")) and \
                    r["reason"][:60] in reason_text
                valued = (_close(factor, r.get("size_factor"))
                          or _close(extra, r.get("extra_edge")))
                if named or valued:
                    touched.append(prow)
                    register_touch("adj:learn:%s" % r["id"], prow)
            ev_bits = []
            if r.get("train_n") is not None:
                ev_bits.append("trained on %s graded, checked "
                               "on %s held back"
                               % (r.get("train_n"), r.get("oos_n")))
            if r.get("oos_expectancy_fraction") is not None:
                ev_bits.append("held-back expectancy %+.2f%% "
                               "(unadjusted $%+.2f -> adjusted "
                               "$%+.2f)"
                               % (100 * float(
                                   r["oos_expectancy_fraction"]),
                                  float(r.get(
                                      "oos_unadjusted_dollars")
                                      or 0),
                                  float(r.get(
                                      "oos_adjusted_dollars")
                                      or 0)))
            detail = (
                "Reviewed: %s.\nFound: %s\nChanged: %s.\n"
                "Picks touched: %s.\nResults since: %s"
                % ("; ".join(ev_bits) or "the recorded evidence "
                   "for %s (%s)" % (r.get("variant_id"),
                                    r.get("band_key")),
                   r.get("reason") or "no reason saved",
                   "; ".join(changed),
                   ("%d pick(s): %s" % (
                       len(touched),
                       ", ".join("#%s %s" % (t["id"], t.get("symbol"))
                                 for t in touched[:6])))
                   if touched else "none recorded -- this "
                   "correction has not been carried by any pick "
                   "yet, so it draws no line",
                   _results_since_text(farm, platform, created,
                                       now)))
            nid = node("adjustment", "adj:learn:%s" % r["id"],
                       "Learning correction",
                       "%s · %s" % (r.get("kind") or "change",
                                    r.get("band_key") or ""),
                       detail, created)
            edges.append([an_learn, nid])
            adj_nodes.append((nid, created))
            events.append({
                "ts": created, "kind": "adjustment",
                "platform": platform, "node_id": nid,
                "label": "%s: learning correction (%s) for %s"
                         % (label, r.get("kind") or "change",
                            r.get("band_key") or "")})
            if packet_named is False and ev and \
                    "packet" in json.dumps(ev).lower():
                edges.append([src_packets, an_learn])

        mine_alloc = [r for r in alloc_adj
                      if r.get("platform") == platform][:_MAX_ADJ]
        by_param = {}
        for r in alloc_adj:
            if r.get("platform") == platform:
                by_param.setdefault(r.get("param"), []).append(r)
        for r in mine_alloc:
            ts = float(r.get("ts") or 0)
            nxt = min([float(x.get("ts") or now + 1)
                       for x in by_param.get(r.get("param"), [])
                       if float(x.get("ts") or 0) > ts]
                      or [now + 1])
            touched = []
            for prow, n, own, sizing in picks_by_platform[platform]:
                alloc = sizing.get("allocation") or {}
                if alloc.get("platform") != platform:
                    continue
                if not (ts <= float(prow.get("created") or 0)
                        < nxt):
                    continue
                if _close(alloc.get(r.get("param")),
                          r.get("after_value"), 0.0011):
                    touched.append(prow)
                    register_touch("adj:alloc:%s" % r["id"], prow)
            ev = _json(r.get("evidence"), {}) or {}
            stats = ev.get("new_settled") or {}
            reviewed = ("the allocation record: %s new settled "
                        "picks, net $%+.2f on $%.2f used, fees "
                        "$%.2f"
                        % (stats.get("n", "?"),
                           float(stats.get("net") or 0),
                           float(stats.get("cost") or 0),
                           float(stats.get("fees") or 0))) \
                if stats else "the allocation record"
            detail = (
                "Reviewed: %s.\nFound: %s\nChanged: %s %s -> %s.\n"
                "Picks touched: %s.\nResults since: %s"
                % (reviewed, r.get("reason") or "no reason saved",
                   r.get("param"), r.get("before_value"),
                   r.get("after_value"),
                   ("%d pick(s): %s" % (
                       len(touched),
                       ", ".join("#%s %s" % (t["id"], t.get("symbol"))
                                 for t in touched[:6])))
                   if touched else "none recorded -- no pick "
                   "has been sized under this value yet, so it "
                   "draws no line",
                   _results_since_text(farm, platform, ts, now)))
            nid = node("adjustment", "adj:alloc:%s" % r["id"],
                       "Allocation change",
                       "%s: %s -> %s" % (r.get("param"),
                                         r.get("before_value"),
                                         r.get("after_value")),
                       detail, ts)
            edges.append([an_alloc, nid])
            adj_nodes.append((nid, ts))
            events.append({
                "ts": ts, "kind": "adjustment",
                "platform": platform, "node_id": nid,
                "label": "%s: allocation change (%s %s -> %s)"
                         % (label, r.get("param"),
                            r.get("before_value"),
                            r.get("after_value"))})

        # Review probes that actually changed settings.
        for r in reviews[:2]:
            before = _json(r.get("settings_before"), {}) or {}
            after = _json(r.get("settings_after"), {}) or {}
            if before == after:
                continue
            text = str(r.get("plain") or "")
            low = text.lower()
            owner = None
            for p in PLATFORMS:
                if p in low or (p == "coins" and "coin" in low):
                    owner = p
                    break
            if owner != platform:
                continue
            diffs = ["%s: %s -> %s" % (k, before.get(k),
                                      after.get(k))
                     for k in sorted(set(before) | set(after))
                     if before.get(k) != after.get(k)][:4]
            nid = node(
                "adjustment", "adj:review:%s" % r["id"],
                "Review change",
                text[:64],
                "Reviewed: the recorded data families in the "
                "review.\nFound: %s\nChanged: %s.\nPicks "
                "touched: judged through the settings above, "
                "not one pick.\nResults since: %s"
                % (text or "no summary saved",
                   "; ".join(diffs) or "settings re-saved",
                   _results_since_text(farm, platform,
                                       float(r.get("ts") or 0),
                                       now)),
                float(r.get("ts") or 0))
            edges.append([an_learn, nid])
            events.append({
                "ts": float(r.get("ts") or 0), "kind": "review",
                "platform": platform, "node_id": nid,
                "label": "%s: learning review changed settings"
                         % label})

        # ---------- picks touched ----------
        shown = []
        seen = set()
        for adj_id, ids in touched_pick_ids.items():
            for pid in ids:
                if pid not in seen:
                    seen.add(pid)
                    shown.append(pid)
        rows_by_id = {r["id"]: (r, n, own, sizing)
                      for r, n, own, sizing
                      in picks_by_platform[platform]}
        shown = sorted(shown, reverse=True)[:_MAX_PICKS]
        for pid in shown:
            prow, n, own, sizing = rows_by_id[pid]
            state = prow.get("state")
            if state in ("settled", "closed") \
                    and prow.get("pnl") is not None:
                result = "finished $%+.2f on $%.2f in" % (
                    float(prow["pnl"]),
                    float(prow.get("dollars") or 0))
            elif state in ("settled", "closed"):
                result = "finished"
            else:
                result = "still open (%s)" % state
            carried = []
            if own.get("learning_factor") is not None:
                carried.append("learning factor %s"
                               % own.get("learning_factor"))
            if own.get("learning_extra_edge"):
                carried.append("extra edge %s"
                               % own.get("learning_extra_edge"))
            alloc = sizing.get("allocation") or {}
            if alloc:
                carried.append("sized by %s's allocation "
                               "record (bound $%s)"
                               % (label, alloc.get("bound")))
            detail = ("Pick #%s: %s (%s).\nResult: %s.\nWhat it "
                      "carried: %s."
                      % (pid, prow.get("symbol"), label, result,
                         "; ".join(carried) or "no recorded "
                         "correction values"))
            nid = node("pick", "pick:%s" % pid,
                       "#%s %s" % (pid, prow.get("symbol") or ""),
                       result, detail,
                       float(prow.get("outcome_ts")
                             or prow.get("created") or 0))
            for adj_id, ids in touched_pick_ids.items():
                if pid in ids:
                    edges.append([adj_id, nid])
            if state in ("settled", "closed") \
                    and prow.get("outcome_ts"):
                events.append({
                    "ts": float(prow["outcome_ts"]),
                    "kind": "graded", "platform": platform,
                    "node_id": nid,
                    "label": "%s: pick #%s graded (%s)"
                             % (label, pid, result)})

        # Newest review is an event even when it changed
        # nothing: a review completed is a learning event.
        if latest_review and platform == "kalshi":
            events.append({
                "ts": float(latest_review.get("ts") or 0),
                "kind": "review", "platform": platform,
                "node_id": an_learn,
                "label": "Learning review completed: %s"
                         % (latest_review.get("plain") or "")[:90]})
        for r in alloc_reviews:
            if r.get("platform") == platform:
                events.append({
                    "ts": float(r.get("ts") or 0),
                    "kind": "review", "platform": platform,
                    "node_id": an_alloc,
                    "label": "%s allocation review: %s"
                             % (label, (r.get("plain") or "")[:90])})
                break

        graph["platforms"][platform] = {"nodes": nodes,
                                        "edges": edges}
    events.sort(key=lambda e: -(e.get("ts") or 0))
    graph["events"] = events[:40]
    return graph
