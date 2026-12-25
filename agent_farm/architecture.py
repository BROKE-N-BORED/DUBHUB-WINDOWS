"""DUBHUB's architecture, exactly as Joshua specified it (day one,
restated 2026-12-18 10:24 AM). Three levels, each its own role:

1. ONE COORDINATOR at the top, with its own workers. The
   coordinator has its own analyzers, its own data, its own logs
   and its own reports, across ALL platforms and ALL trades. It
   COMPILES what every platform and trade is doing into one
   snapshot, then DISTRIBUTES that snapshot to (a) the platform
   pickers and (b) the platform analyzer teams. Compilation and
   distribution are a real, distinct step here
   (``CoordinatorCompiler``), with their own tables
   (``coord_compilations`` / ``coord_distributions``) -- the
   coordinator's own log and report of what it compiled and who
   it handed it to.

2. Each PLATFORM has its own team: its own analyzer and its own
   picker, its own data and its own algorithms.
   ``AnalyzerTeam`` ANALYZES ONLY: it reads the platform's saved
   market data plus the coordinator's compiled snapshot and the
   history crew's corrections, and writes analyses
   (``platform_analyses``). An analyzer never writes a pick, a
   signal or a trade -- there is no code path here that can.
   ``PickerTeam`` PICKS ONLY: it reads analyses and the compiled
   distribution (and refuses to decide without a fresh one), and
   writes picker decisions (``picker_decisions``). A picker never
   analyzes: every chance it uses came from an analyzer's row.

3. EACH PICK gets its OWN team (``PickTeam``, one instance per
   pick, recorded in ``pick_teams``). The pick's team watches the
   market for THAT trade and manages it -- still good, back out,
   hold, or exit -- according to its platform and what the trade
   is. Every watch is recorded in ``pick_team_checks``. For Kalshi
   the team's watch runs the pick chain's per-pick monitor for
   that one pick only; for Polymarket the lane's per-pick monitor
   records through this team; for coins and every other lane the
   team judges from the pick's own plan and the platform
   analyzer's fresh analysis of its market.

The HISTORY/RECORDS crew is separate from all three: it analyzes
history, logs, reports and records and feeds corrections back
(``history_cycle`` -- learning, library, predictor fit). It runs
from the Records Keeper's background pass, never from a picker,
never from a trade finish, and it never picks and never does
live market analysis.

Data flow, in order, every cycle:
platform/market data (saved by the paced lanes)
  -> CoordinatorCompiler.compile()      (coordinator's own work)
  -> CoordinatorCompiler.distribute()   (to analyzer teams + pickers)
  -> AnalyzerTeam.refresh() per platform (analyzer's own data)
  -> PickerTeam / lane pickers pick, using analyses + distribution
  -> execute_picker_takes()             (the lane execution step:
     each recorded "take" is handed to its platform lane, which
     re-judges it on the current real book after fees at the edge
     analyst's bar and either trades it through the lane's normal
     paper path or refuses it with the lane's reason; the outcome
     is recorded in picker_executions, once per decision)
  -> PickTeam per pick watches and manages what was picked.
"""
import json
import sqlite3
import time

PLATFORMS = ("kalshi", "polymarket", "coins")
LANE_PLATFORM = {"kalshi": "kalshi", "shadow-kalshi": "kalshi",
                 "polymarket": "polymarket", "coins": "coins"}
FRESH_SECONDS = 600          # an analysis/distribution is fresh
# Dedupe guard, not a worker timer: the app window and the
# watcher both call the coordinator cycle when a poll arrives,
# and one compile per minute serves both callers.
COMPILE_THROTTLE = 45
# BACKSTOP only (events.py): the history crew's real trigger
# is new graded evidence landing -- a settlement, a grading --
# which fires an alert and runs the pass on the event. This
# cadence remains solely to catch evidence that arrived
# without an event (an older write path, a lost alert).
HISTORY_THROTTLE = 600

SCHEMA = """
CREATE TABLE IF NOT EXISTS coord_compilations(
  id INTEGER PRIMARY KEY, ts REAL, summary TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS coord_distributions(
  id INTEGER PRIMARY KEY, compilation_id INTEGER, ts REAL,
  target_role TEXT, platform TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS coord_dist_target
  ON coord_distributions(target_role, platform, ts);
CREATE TABLE IF NOT EXISTS platform_analyses(
  id INTEGER PRIMARY KEY, platform TEXT, market_key TEXT, ts REAL,
  model_prob REAL, market_prob REAL, calibrated_prob REAL,
  band_json TEXT, source TEXT,
  UNIQUE(platform, market_key));
CREATE TABLE IF NOT EXISTS picker_decisions(
  id INTEGER PRIMARY KEY, platform TEXT, market_key TEXT, ts REAL,
  analysis_id INTEGER, compilation_id INTEGER, decision TEXT,
  reason TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS picker_executions(
  decision_id INTEGER PRIMARY KEY, ts REAL, outcome TEXT,
  reason TEXT, pick_id INTEGER, platform TEXT, market_key TEXT);
CREATE TABLE IF NOT EXISTS pick_teams(
  pick_id INTEGER PRIMARY KEY, platform TEXT, kind TEXT,
  created_ts REAL, state TEXT DEFAULT 'watching');
CREATE TABLE IF NOT EXISTS pick_team_checks(
  id INTEGER PRIMARY KEY, pick_id INTEGER, ts REAL,
  decision TEXT, reason TEXT, numbers_json TEXT);
CREATE INDEX IF NOT EXISTS pick_team_checks_pick
  ON pick_team_checks(pick_id, ts);
CREATE TABLE IF NOT EXISTS process_events(
  id INTEGER PRIMARY KEY, ts REAL, process TEXT, platform TEXT,
  market_key TEXT, decision TEXT, reason TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS process_events_process
  ON process_events(process, ts);
"""


def ensure_schema(farm):
    # Once per Farm object: executescript commits, so this must
    # never run inside a pick transaction after the first pass
    # (the coordinator cycle runs it before any picking starts).
    if getattr(farm, "_arch_schema_done", False):
        return
    farm.db.executescript(SCHEMA)
    farm._arch_schema_done = True


def record_process_event(farm, process, decision, reason, platform=None,
                         market_key=None, payload=None, now=None):
    """Write why a process stopped, waited, skipped or failed.

    This is the traceability record for work that does not naturally
    produce a pick, refusal or lane heartbeat.  The reason is stored
    verbatim at the point the process makes the decision; callers pass
    the value/evidence that caused it rather than a generic label.
    Recording must never mask the original outcome, so callers in an
    exception path may use this directly and inspect the returned id.
    """
    now = time.time() if now is None else now
    ensure_schema(farm)
    return farm.ex(
        "INSERT INTO process_events(ts, process, platform, market_key,"
        " decision, reason, payload) VALUES(?,?,?,?,?,?,?)",
        (now, str(process), platform, market_key, str(decision),
         str(reason), json.dumps(payload or {}, default=str)))


def _lane_rows(farm, platform):
    lanes = [k for k, v in LANE_PLATFORM.items() if v == platform]
    marks = ",".join("?" * len(lanes))
    row = farm.one(
        "SELECT COUNT(*) n, "
        "SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) open_n, "
        "SUM(CASE WHEN state='settled' THEN 1 ELSE 0 END) fin_n, "
        "SUM(CASE WHEN state='settled' AND pnl>0 THEN 1 ELSE 0 END) w, "
        "SUM(CASE WHEN state='settled' AND pnl<=0 THEN 1 ELSE 0 END) l, "
        "COALESCE(SUM(CASE WHEN state='settled' THEN pnl ELSE 0 END),0) pnl "
        "FROM dynamic_picks WHERE lane IN (%s)" % marks, tuple(lanes))
    return {k: (row.get(k) or 0) for k in
            ("n", "open_n", "fin_n", "w", "l", "pnl")}


# ------------------------------------------------------------------
# Level 1 -- the coordinator: compile everything, distribute it.
# ------------------------------------------------------------------

class CoordinatorCompiler:
    """The coordinator's own analyzer/report worker. It reads
    every platform and every trade, compiles one snapshot (its
    own data, in coord_compilations), and distributes it to the
    analyzer teams and the pickers (coord_distributions). It
    makes no picks and no analyses of any single market."""

    def __init__(self, farm):
        self.farm = farm
        ensure_schema(farm)

    def compile(self, now=None):
        now = time.time() if now is None else now
        farm = self.farm
        try:
            from .money import unified_money
            uni = unified_money(farm.db, now)
            money = ({"worth": uni.get("worth"),
                      "cash": uni.get("cash"),
                      "in_trades": uni.get("in_trades"),
                      "set_aside": uni.get("vault"),
                      "mismatch": uni.get("reconciliation_mismatch")}
                     if uni else {"worth": None})
        except Exception as e:
            money = {"error": "%s: %s" % (type(e).__name__, e)}
        try:
            from . import governor
            gov = {g["lane"]: {"fraction": g.get("fraction"),
                               "multiplier": g.get("multiplier"),
                               "blocked": g.get("blocked"),
                               "skill": g.get("skill")}
                   for g in governor.evaluate_all(farm, now)}
        except Exception as e:
            gov = {"error": "%s: %s" % (type(e).__name__, e)}
        fits = {}
        try:
            for r in farm.q("SELECT lane, kind, steers FROM "
                            "calibration_fits"):
                fits[r["lane"]] = {"kind": r["kind"],
                                   "steers": bool(r["steers"])}
        except Exception:
            fits = {}
        platforms = {}
        for p in PLATFORMS:
            platforms[p] = dict(_lane_rows(farm, p),
                                governor=(gov or {}).get(p),
                                packet_fit=fits.get(p))
        open_picks = farm.one(
            "SELECT COUNT(*) n FROM dynamic_picks WHERE state='open'")
        payload = {"ts": now, "money": money, "governor": gov,
                   "platforms": platforms,
                   "open_picks": (open_picks or {}).get("n") or 0}
        summary = ("Coordinator compiled all platforms: worth %s, "
                   "%d open picks; Kalshi %s, Polymarket %s, "
                   "Coins %s." % (
                       ("$%.2f" % money["worth"])
                       if money.get("worth") is not None else "unknown",
                       payload["open_picks"],
                       _plain_lane(platforms["kalshi"]),
                       _plain_lane(platforms["polymarket"]),
                       _plain_lane(platforms["coins"])))
        cid = farm.ex("INSERT INTO coord_compilations(ts, summary, "
                      "payload) VALUES(?,?,?)",
                      (now, summary, json.dumps(payload, default=str)))
        return {"id": cid, "ts": now, "summary": summary,
                "payload": payload}

    def distribute(self, compilation, now=None):
        """Hand the compiled snapshot to (a) each platform's
        picker and (b) each platform's analyzer team, plus the
        full snapshot to the history/records crew. Every hand-off
        is a row: the coordinator's own distribution log."""
        now = compilation["ts"] if now is None else now
        farm = self.farm
        payload = compilation["payload"]
        made = 0
        # One unit of work (v2.4.19): the seven distribution
        # rows land at one commit inside an explicit transaction
        # scope, instead of seven commits statement by statement
        # -- and a failure mid-distribution leaves no partial
        # distribution behind for the retry to trip over.
        with farm.transaction():
            for p in PLATFORMS:
                slice_ = {"platform": p,
                          "lane": payload["platforms"].get(p),
                          "money": payload["money"],
                          "open_picks": payload["open_picks"],
                          "compiled_ts": payload["ts"]}
                for role in ("analyzer_team", "picker"):
                    farm.ex("INSERT INTO coord_distributions"
                            "(compilation_id, ts, target_role, platform,"
                            " payload) VALUES(?,?,?,?,?)",
                            (compilation["id"], now, role, p,
                             json.dumps(slice_, default=str)))
                    made += 1
            farm.ex("INSERT INTO coord_distributions(compilation_id, ts,"
                    " target_role, platform, payload) VALUES(?,?,?,?,?)",
                    (compilation["id"], now, "history_records", "all",
                     json.dumps(payload, default=str)))
        return made + 1

    def latest_distribution(self, platform, role, now=None):
        now = time.time() if now is None else now
        row = self.farm.one(
            "SELECT * FROM coord_distributions WHERE platform=? "
            "AND target_role=? ORDER BY ts DESC LIMIT 1",
            (platform, role))
        if not row or now - (row.get("ts") or 0) > FRESH_SECONDS:
            return None
        try:
            row = dict(row, payload=json.loads(row.get("payload")
                                               or "{}"))
        except Exception:
            row = dict(row, payload={})
        return row


def _plain_lane(d):
    return ("%d finished (%dW/%dL, %+.2f), %d open"
            % (d.get("fin_n") or 0, d.get("w") or 0, d.get("l") or 0,
               d.get("pnl") or 0.0, d.get("open_n") or 0))


# ------------------------------------------------------------------
# Level 2 -- per-platform teams: an analyzer and a picker each.
# ------------------------------------------------------------------

class AnalyzerTeam:
    """One platform's analyzer. ANALYZES ONLY. Its live entry
    points (calibrate / model_prob / wide_adjustment) are the
    ONLY live path from a picker to the history crew's
    corrections: the analyzer reads those corrections, the
    picker never does. refresh() writes this platform's analyses
    of its latest saved markets. Nothing here writes a pick, a
    signal, an intent or a trade."""

    def __init__(self, farm, platform, ensure=True):
        if platform not in PLATFORMS:
            raise ValueError("unknown platform %r" % platform)
        self.farm = farm
        self.platform = platform
        # Picker-path constructions pass ensure=False: the live
        # analysis entry points use no architecture table, and a
        # schema script must never land inside a pick transaction.
        if ensure:
            ensure_schema(farm)

    # -- live analysis (what pickers consume) ----------------------
    def calibrate(self, raw_prob, price=None, side=None,
                  seconds_left=None, now=None):
        """The history crew's band correction, applied by the
        analyzer. Returns the learning band dict or None."""
        from .learning import band_calibration
        return band_calibration(self.farm, self.platform, raw_prob,
                                price=price, side=side,
                                seconds_left=seconds_left,
                                before=now)

    def analytics(self, snap, window, book, seconds_left, now=None):
        """Kalshi's analytics block for one candidate: the recorded
        features and the fitted model's prediction, computed by the
        analyzer team (analytics.py is the analyzer's own tool).
        Returns (features, prediction); (None, None) on failure,
        exactly as the picker's inline call behaved before."""
        if self.platform != "kalshi":
            return None, None
        from . import analytics as _analytics
        try:
            feats = _analytics.current_features(
                self.farm, window["ticker"], now,
                spot=snap.get("standin") or snap.get("price"),
                target=window.get("target"), book=book)
            pred = _analytics.predict_up(
                self.farm, (feats or {}).get("distance_vol_units"),
                seconds_left, snap.get("yes_ask"), now)
            return feats, pred
        except Exception as exc:
            reason = ("Kalshi analytics did not run for %s: %s: %s. "
                      "The candidate was judged without the analytics "
                      "block, and this failure is recorded instead of "
                      "being mistaken for 'no model view'."
                      % ((window or {}).get("ticker"), type(exc).__name__,
                         exc))
            try:
                record_process_event(
                    self.farm, "analyzer_team.analytics", "error", reason,
                    platform=self.platform,
                    market_key=(window or {}).get("ticker"),
                    payload={"error_type": type(exc).__name__,
                             "error": str(exc)}, now=now)
            except Exception:
                pass
            return None, None

    def wide_adjustment(self, candidate, now=None):
        """The all-record adjustment, read by the analyzer."""
        from .learning import all_data_adjustment
        return all_data_adjustment(self.farm, candidate, now)

    # -- the analyzer's own stored analyses -------------------------
    def _store(self, market_key, model_prob, market_prob, band,
               source, now):
        calibrated = (band or {}).get("prob")
        self.farm.ex(
            "INSERT INTO platform_analyses(platform, market_key, ts,"
            " model_prob, market_prob, calibrated_prob, band_json,"
            " source) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(platform,"
            " market_key) DO UPDATE SET ts=excluded.ts,"
            " model_prob=excluded.model_prob,"
            " market_prob=excluded.market_prob,"
            " calibrated_prob=excluded.calibrated_prob,"
            " band_json=excluded.band_json, source=excluded.source",
            (self.platform, market_key, now, model_prob, market_prob,
             calibrated, json.dumps(band, default=str)
             if band else None, source))

    def refresh(self, now=None):
        """Analyze this platform's latest saved markets (saved by
        the paced lanes, never fetched here) and store one
        analysis per market. Returns how many were analyzed."""
        now = time.time() if now is None else now
        farm, made = self.farm, 0
        if self.platform == "kalshi":
            for r in farm.q(
                    "SELECT s.* FROM kalshi_snapshots s JOIN "
                    "(SELECT ticker, MAX(ts) mt FROM kalshi_snapshots "
                    "WHERE ts>? GROUP BY ticker) m "
                    "ON s.ticker=m.ticker AND s.ts=m.mt LIMIT 25",
                    (now - 3600,)):
                if r.get("yes_ask") is None:
                    continue
                band = None
                try:
                    band = self.calibrate(r["yes_ask"],
                                          price=r["yes_ask"],
                                          side="yes",
                                          seconds_left=r.get(
                                              "seconds_left"), now=now)
                except Exception as exc:
                    reason = ("Kalshi calibration did not run for %s: "
                              "%s: %s. The saved market price was still "
                              "analyzed, with no calibrated chance "
                              "invented." % (r["ticker"],
                                             type(exc).__name__, exc))
                    band = {"calibration_error": reason}
                    try:
                        record_process_event(
                            farm, "analyzer_team.refresh", "error", reason,
                            platform=self.platform, market_key=r["ticker"],
                            payload={"error_type": type(exc).__name__,
                                     "error": str(exc)}, now=now)
                    except Exception:
                        pass
                self._store(r["ticker"], None, r["yes_ask"], band,
                            "kalshi_snapshots", now)
                made += 1
        elif self.platform == "polymarket":
            for r in farm.q(
                    "SELECT b.* FROM polymarket_orderbooks b JOIN "
                    "(SELECT market_id, MAX(ts) mt FROM "
                    "polymarket_orderbooks WHERE ts>? GROUP BY "
                    "market_id) m ON b.market_id=m.market_id "
                    "AND b.ts=m.mt LIMIT 25", (now - 3600,)):
                if r.get("best_ask") is None:
                    continue
                band = None
                try:
                    band = self.calibrate(r["best_ask"],
                                          price=r["best_ask"],
                                          side="yes", now=now)
                except Exception as exc:
                    reason = ("Polymarket calibration did not run for "
                              "%s: %s: %s. The saved market price was "
                              "still analyzed, with no calibrated chance "
                              "invented." % (r["market_id"],
                                             type(exc).__name__, exc))
                    band = {"calibration_error": reason}
                    try:
                        record_process_event(
                            farm, "analyzer_team.refresh", "error", reason,
                            platform=self.platform,
                            market_key=r["market_id"],
                            payload={"error_type": type(exc).__name__,
                                     "error": str(exc)}, now=now)
                    except Exception:
                        pass
                self._store(r["market_id"], None, r["best_ask"],
                            band, "polymarket_orderbooks", now)
                made += 1
        else:  # coins: the analyzer's read of each coin's last scan
            for r in farm.q(
                    "SELECT s.* FROM spot_scans s JOIN "
                    "(SELECT product, MAX(ts) mt FROM spot_scans "
                    "WHERE ts>? GROUP BY product) m "
                    "ON s.product=m.product AND s.ts=m.mt LIMIT 25",
                    (now - 3600,)):
                band = {"price": r.get("price"),
                        "atr_pct": r.get("atr_pct"),
                        "score": r.get("score"),
                        "state": r.get("state")}
                self._store(r["product"], None, None, band,
                            "spot_scans", now)
                made += 1
        return made

    def latest(self, market_key, now=None):
        now = time.time() if now is None else now
        row = self.farm.one(
            "SELECT * FROM platform_analyses WHERE platform=? "
            "AND market_key=?", (self.platform, market_key))
        if not row or now - (row.get("ts") or 0) > FRESH_SECONDS:
            return None
        return row


class PickerTeam:
    """One platform's picker. PICKS ONLY. It decides from the
    analyzer team's stored analysis plus the coordinator's
    compiled distribution for its platform -- and will not decide
    at all without a fresh distribution, because picking from
    uncompiled, undistributed data is exactly the merged flow
    this architecture replaces. Its decision is recorded in
    picker_decisions; turning a decision into a paper trade is
    the lane execution step, downstream of the pick
    (``execute_picker_takes`` below).

    The pick itself carries NO bar of its own: a "take" means the
    analyzer's chance stands above the market price in the
    analysis, so there is a candidate worth the lane's time. The
    binding advantage test is the lane's, applied at execution on
    the real book, after fees, at the edge analyst's current
    worker-set bar -- the same gates a direct lane pick must
    pass. (This picker used to demand a hard-coded 1% gross gap
    here; a fixed bar in the pick step, blind to fees and to the
    analyst's values, was a governor-principle defect, removed
    2026-12-20 on Joshua's D1 ruling.)"""

    def __init__(self, farm, platform):
        if platform not in PLATFORMS:
            raise ValueError("unknown platform %r" % platform)
        self.farm = farm
        self.platform = platform
        ensure_schema(farm)

    def decide(self, market_key, now=None):
        now = time.time() if now is None else now
        farm = self.farm
        dist = CoordinatorCompiler(farm).latest_distribution(
            self.platform, "picker", now)
        if dist is None:
            reason = ("Picker waited for %s: no fresh compiled snapshot "
                      "from the coordinator for the %s platform was in "
                      "the record at this check, so no pick was judged "
                      "from uncompiled data." % (market_key, self.platform))
            did = farm.ex(
                "INSERT INTO picker_decisions(platform, market_key, ts,"
                " analysis_id, compilation_id, decision, reason, payload)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (self.platform, market_key, now, None, None, "wait",
                 reason, json.dumps(
                     {"blocked_by": "missing_fresh_coordinator_distribution"},
                     default=str)))
            return {"id": did, "decision": "wait", "reason": reason}
        analysis = AnalyzerTeam(farm, self.platform).latest(
            market_key, now)
        if analysis is None:
            reason = ("Picker waited for %s: the %s analyzer team has no "
                      "fresh analysis of this market in the record at "
                      "this check, so the picker judged nothing from "
                      "stale analysis." % (market_key, self.platform))
            did = farm.ex(
                "INSERT INTO picker_decisions(platform, market_key, ts,"
                " analysis_id, compilation_id, decision, reason, payload)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (self.platform, market_key, now, None,
                 dist.get("compilation_id"), "wait", reason,
                 json.dumps({"blocked_by": "missing_fresh_analysis",
                             "compilation_id": dist.get("compilation_id")},
                            default=str)))
            return {"id": did, "decision": "wait", "reason": reason,
                    "compilation_id": dist.get("compilation_id")}
        prob = analysis.get("calibrated_prob")
        if prob is None:
            prob = analysis.get("market_prob")
        market = analysis.get("market_prob")
        decision, reason = "skip", "no edge in the analysis"
        if prob is not None and market is not None:
            edge = prob - market
            if edge > 0:
                decision = "take"
                reason = ("analyzer chance %.3f vs market %.3f "
                          "(gap %+.3f), on the coordinator's "
                          "compiled snapshot: a candidate for the "
                          "lane execution step, which re-judges it "
                          "on the real book after fees at the edge "
                          "analyst's bar before any paper money "
                          "moves" % (prob, market, edge))
            else:
                reason = ("analyzer chance %.3f vs market %.3f "
                          "(gap %+.3f): the analyzer sees no "
                          "advantage over the price, so there is "
                          "no candidate to hand the lane"
                          % (prob, market, edge))
        did = farm.ex(
            "INSERT INTO picker_decisions(platform, market_key, ts,"
            " analysis_id, compilation_id, decision, reason, payload)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (self.platform, market_key, now, analysis.get("id"),
             dist.get("compilation_id"), decision, reason,
             json.dumps({"prob": prob, "market": market},
                        default=str)))
        return {"id": did, "decision": decision, "reason": reason,
                "analysis_id": analysis.get("id"),
                "compilation_id": dist.get("compilation_id")}


# ------------------------------------------------------------------
# The lane execution step -- downstream of the pick (Joshua's D1
# ruling, 2026-12-20: the picker layer is made to work as designed,
# never retired).
#
# PickerTeam PICKS ONLY: a recorded "take" is a candidate, not an
# order. This step is the missing half of the design: fired from
# the coordinator cycle (the cycle is the trigger; nothing here
# runs on its own clock), it hands every recorded take to its
# platform lane's EXISTING execution path. The lane re-judges the
# candidate on the current real book, after fees, at the edge
# analyst's current worker-set bar -- the same gates a direct lane
# pick must pass. A take that passes trades through the lane's
# normal paper path (money code, set-aside, records). A take that
# fails is recorded REFUSED with the lane's own reason, in the
# lane's own records and in picker_executions. A take too old to
# judge -- older than FRESH_SECONDS, the freshness the analyzer
# layer itself uses -- is recorded CLOSED as stale, never traded
# on a stale pick and never left looking pending forever.
#
# Idempotent by the record: picker_executions holds one row per
# decision (decision_id is its primary key), a take with a row is
# never handed to a lane twice, and a restarted cycle resumes
# from the record -- takes with no row are exactly the work left.
# ------------------------------------------------------------------

def _execution_stopped(farm):
    """The Emergency Stop, read exactly as the lanes read it:
    either saved stop flag blocks new entries (TradingHive.
    is_stopped's own rule)."""
    trading = getattr(farm, "trading", None)
    is_stopped = getattr(trading, "is_stopped", None)
    if callable(is_stopped):
        try:
            return bool(is_stopped())
        except Exception:
            pass
    get = getattr(farm, "get_setting", None)
    return bool(get) and (get("farm_stopped") == "1"
                          or get("trading_stopped") == "1")


def _execute_kalshi_take(farm, take, now):
    """Hand one Kalshi take to the Kalshi lane's own one-market
    pass (PickChain.process_kalshi): the lane's recorded window,
    its latest recorded real order book and its latest live
    snapshot are the current book it re-judges on, with every
    gate, the fill recheck and the money code the lane runs for
    any direct pick. Returns (outcome, reason, pick_id)."""
    trading = getattr(farm, "trading", None)
    picks = getattr(trading, "picks", None) if trading else None
    if picks is None:
        return ("closed", "The Kalshi lane is not running on this "
                "farm, so the take had no lane execution path to "
                "hand it to.", None)
    ticker = take.get("market_key")
    window = None
    try:
        window = trading.window(ticker)
    except Exception:
        window = None
    if not window:
        scout = farm.one("SELECT * FROM scout_markets WHERE "
                         "ticker=?", (ticker,))
        window = dict(scout) if scout else None
    if not window:
        return ("closed", "The Kalshi lane has no window recorded "
                "for %s, so there is no market left to re-judge on "
                "a real book." % ticker, None)
    if window.get("close_ts") and float(window["close_ts"]) <= now:
        return ("closed", "The Kalshi market %s already closed, "
                "so the take is closed unexecuted; there is no "
                "book left to judge it on." % ticker, None)
    book_row = farm.one(
        "SELECT * FROM kalshi_orderbooks WHERE ticker=? ORDER BY "
        "receipt_ts DESC, id DESC LIMIT 1", (ticker,))
    if not book_row:
        return ("closed", "The Kalshi lane has no real order book "
                "recorded for %s, so there was no current book to "
                "re-judge the take on." % ticker, None)
    snap_row = farm.one(
        "SELECT * FROM kalshi_snapshots WHERE ticker=? AND "
        "source='live' ORDER BY ts DESC, id DESC LIMIT 1",
        (ticker,))
    if not snap_row:
        return ("closed", "The Kalshi lane has no live snapshot "
                "recorded for %s, so there was no current spot to "
                "re-judge the take against." % ticker, None)
    book = {"id": book_row["id"], "ticker": ticker,
            "receipt_ts": book_row["receipt_ts"],
            "yes": json.loads(book_row["yes_bids_json"] or "[]"),
            "no": json.loads(book_row["no_bids_json"] or "[]")}
    before = {r["id"] for r in farm.q(
        "SELECT id FROM dynamic_picks WHERE lane IN "
        "('kalshi','shadow-kalshi') AND symbol=?", (ticker,))}
    asset = str(window.get("asset") or "BTC").upper()
    out = picks.process_kalshi(dict(snap_row), dict(window), book,
                               now, asset=asset)
    after = [r for r in farm.q(
        "SELECT * FROM dynamic_picks WHERE lane IN "
        "('kalshi','shadow-kalshi') AND symbol=? ORDER BY id",
        (ticker,)) if r["id"] not in before]
    for r in after:
        if r.get("state") in ("open", "pending") \
                and (r.get("dollars") or 0) > 0:
            return ("executed",
                    "The Kalshi lane re-judged %s on its recorded "
                    "real book and took it through its normal "
                    "paper path: pick %d is %s with $%.2f in."
                    % (ticker, r["id"], r["state"],
                       r.get("dollars") or 0.0), r["id"])
    for r in after:
        if r.get("state") == "refused":
            return ("refused",
                    r.get("reason") or (
                        "The Kalshi lane refused %s on its "
                        "recorded real book." % ticker), r["id"])
    candidate = (out or {}).get("candidate")
    if candidate is None:
        existing = farm.one(
            "SELECT id FROM dynamic_picks WHERE lane IN "
            "('kalshi','shadow-kalshi') AND symbol=? AND state "
            "IN ('pending','open') ORDER BY id LIMIT 1", (ticker,))
        if existing:
            return ("closed",
                    "The Kalshi lane already has pick %d pending "
                    "or open on %s, so this take added nothing; "
                    "the lane monitors the trade it already has."
                    % (existing["id"], ticker), existing["id"])
        return ("closed",
                "The Kalshi lane judged no new candidate for %s "
                "on its current book, so the take is closed with "
                "nothing traded." % ticker, None)
    why = (candidate.get("data_error")
           or candidate.get("timeframe_error")
           or candidate.get("analyst_error"))
    return ("refused",
            why or ("The Kalshi lane judged its candidate for %s "
                    "on the recorded real book and took nothing."
                    % ticker), None)


def _execute_polymarket_take(farm, take, now, lane=None):
    """Hand one Polymarket take to the Polymarket lane's own
    one-market execution (PolymarketLane.execute_market): the
    lane fetches the market and its real CLOB book and runs the
    same evaluate / intent / paper-create path its poll cycle
    runs. Returns (outcome, reason, pick_id)."""
    if lane is None:
        from .polymarket import PolymarketLane
        lane = PolymarketLane(farm)
    out = lane.execute_market(take.get("market_key"), now)
    return (out.get("outcome") or "closed",
            out.get("reason") or (
                "The Polymarket lane recorded no reason for "
                "market %s." % take.get("market_key")),
            out.get("pick_id"))


def _execute_coins_take(farm, take, now):
    """Hand one coins take to the coin lane's own saved-scan
    judging (SpotLanes._judge_scan -- the same entry the lane
    uses to judge a saved scan, which runs PickChain.
    coin_candidates through the full chain and starts campaigns
    only as configured). The candidate is the product's latest
    saved scan row: the lane's own current read of that coin.
    Returns (outcome, reason, pick_id)."""
    spot = getattr(farm, "spot", None)
    picks = getattr(getattr(farm, "trading", None), "picks", None)
    if spot is None or picks is None:
        return ("closed", "The coin lane is not running on this "
                "farm, so the take had no lane execution path to "
                "hand it to.", None)
    product = take.get("market_key")
    row = farm.one("SELECT * FROM spot_scans WHERE product=? "
                   "ORDER BY ts DESC, id DESC LIMIT 1", (product,))
    if not row:
        return ("closed", "The coin lane has no saved scan for "
                "%s, so there is no current read to re-judge the "
                "take on." % product, None)
    row = dict(row)
    try:
        row["detail"] = json.loads(row.get("detail") or "{}")
    except Exception:
        row["detail"] = {}
    before = {r["id"] for r in farm.q(
        "SELECT id FROM dynamic_picks WHERE lane='coins' AND "
        "symbol=?", (product,))}
    result = {}
    spot._judge_scan([row], float(row.get("ts") or now), now,
                     spot.settings(), result)
    after = [r for r in farm.q(
        "SELECT * FROM dynamic_picks WHERE lane='coins' AND "
        "symbol=? ORDER BY id", (product,))
             if r["id"] not in before]
    for r in after:
        if r.get("state") in ("open", "pending") \
                and (r.get("dollars") or 0) > 0:
            return ("executed",
                    "The coin lane re-judged its saved scan for "
                    "%s through the full pick chain and took it: "
                    "pick %d is %s with $%.2f in."
                    % (product, r["id"], r["state"],
                       r.get("dollars") or 0.0), r["id"])
    for r in after:
        if r.get("state") == "refused":
            return ("refused",
                    r.get("reason") or (
                        "The coin lane refused %s on its saved "
                        "scan." % product), r["id"])
    return ("closed",
            result.get("reason") or (
                "The coin lane judged its saved scan for %s and "
                "opened nothing, so the take is closed with "
                "nothing traded." % product), None)


def execute_picker_takes(farm, now=None, polymarket_lane=None):
    """The lane execution step for every picker take on record
    that has not been executed yet. Fired by the coordinator
    cycle right after the picker teams decide (see
    coordinator_cycle); it is a worker on that trigger, not a
    timer of its own. Returns counts and per-take details.

    Each take is claimed on the record BEFORE its lane sees
    it (v2.4.18): the picker_executions row is inserted with
    outcome "executing" first -- decision_id is the primary
    key, so the claim is the duplicate guard -- the lane runs,
    and its outcome then replaces the claim. Before this
    version the row was written after the trade it recorded,
    so a concurrent pass could execute the same take twice
    and a crash in between left a trade whose take still
    looked unexecuted."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    if _execution_stopped(farm):
        reason = ("Picker execution waited: the Emergency Stop "
                  "is on, so no picker take was handed to a lane. "
                  "The takes stay on the record; any the stop "
                  "outlasts past their freshness are closed as "
                  "stale when execution resumes.")
        try:
            record_process_event(farm, "picker_execution", "wait",
                                 reason, now=now)
        except Exception:
            pass
        return {"stopped": True, "executed": 0, "refused": 0,
                "closed": 0, "details": []}
    takes = farm.q(
        "SELECT d.*, e.outcome AS claim_outcome FROM "
        "picker_decisions d LEFT JOIN picker_executions e ON "
        "e.decision_id=d.id WHERE d.decision='take' AND "
        "(e.decision_id IS NULL OR e.outcome='executing') "
        "ORDER BY d.ts, d.id")
    counts = {"executed": 0, "refused": 0, "closed": 0}
    details = []
    for take in takes:
        age = now - (take.get("ts") or 0)
        if take.get("claim_outcome") == "executing":
            # A claim with no outcome: an earlier pass claimed
            # this take and the process stopped before the
            # lane answered (v2.4.18 -- before this version the
            # execution row was written only after the trade,
            # so this state could not exist; now the claim IS
            # the record, and an unfinished one is visible).
            if age <= FRESH_SECONDS:
                # Still inside the freshness window: the pass
                # that claimed it may still be running (the
                # watcher and the window both call this cycle).
                # Leave the claim exactly as it stands.
                continue
            # Past freshness the claim can never complete, and
            # whether its lane traded is not knowable from the
            # claim -- the pick records are the truth for that.
            # Close it as interrupted and never hand the take
            # to a lane again: a second hand-off is exactly how
            # one take becomes two trades.
            outcome, reason, pick_id = (
                "closed",
                "This take's execution claim never finished: "
                "the process stopped after claiming it and "
                "before the lane's outcome was recorded, so "
                "whether the lane traded is not known from "
                "this record -- the pick records are the truth "
                "for that. The take is closed as interrupted "
                "and is never handed to a lane again, because "
                "handing it over twice is how a take becomes "
                "two trades.", None)
            farm.ex(
                "UPDATE picker_executions SET ts=?, outcome=?, "
                "reason=?, pick_id=? WHERE decision_id=?",
                (now, outcome, reason, pick_id, take["id"]))
            counts[outcome] = counts.get(outcome, 0) + 1
            details.append({"decision_id": take["id"],
                            "platform": take.get("platform"),
                            "market_key": take.get("market_key"),
                            "outcome": outcome, "reason": reason,
                            "pick_id": pick_id})
            continue
        # Claim the take BEFORE any lane sees it (v2.4.18):
        # decision_id is the table's primary key, so the
        # claim insert itself is the guard -- a concurrent
        # pass that loses the race gets the key conflict and
        # skips, and a crash after this point leaves the claim
        # on the record instead of a trade nobody recorded.
        try:
            farm.ex(
                "INSERT INTO picker_executions(decision_id, "
                "ts, outcome, reason, pick_id, platform, "
                "market_key) VALUES(?,?,?,?,?,?,?)",
                (take["id"], now, "executing",
                 "Execution claimed: the lane is being handed "
                 "this take now; the lane's outcome replaces "
                 "this record when it answers.", None,
                 take.get("platform"), take.get("market_key")))
        except sqlite3.IntegrityError:
            continue
        if age > FRESH_SECONDS:
            outcome, reason, pick_id = (
                "closed",
                "This take was recorded %.0f seconds ago, past "
                "the %d-second freshness the analyzer layer "
                "itself uses, so it was closed unexecuted rather "
                "than traded on a stale pick."
                % (age, FRESH_SECONDS), None)
        else:
            try:
                if take.get("platform") == "kalshi":
                    outcome, reason, pick_id = \
                        _execute_kalshi_take(farm, take, now)
                elif take.get("platform") == "polymarket":
                    outcome, reason, pick_id = \
                        _execute_polymarket_take(
                            farm, take, now, lane=polymarket_lane)
                elif take.get("platform") == "coins":
                    outcome, reason, pick_id = \
                        _execute_coins_take(farm, take, now)
                else:
                    outcome, reason, pick_id = (
                        "closed",
                        "No lane execution path exists for "
                        "platform %r, so the take is closed "
                        "unexecuted." % (take.get("platform"),),
                        None)
            except Exception as e:
                outcome, reason, pick_id = (
                    "closed",
                    "The lane execution step failed on this "
                    "take (%s: %s). The failure is recorded "
                    "here and in process_events, and the take "
                    "is closed rather than retried forever or "
                    "left looking pending."
                    % (type(e).__name__, e), None)
                try:
                    record_process_event(
                        farm, "picker_execution", "error",
                        "Picker execution failed on decision %s "
                        "(%s %s): %s: %s."
                        % (take.get("id"), take.get("platform"),
                           take.get("market_key"),
                           type(e).__name__, e),
                        platform=take.get("platform"),
                        market_key=take.get("market_key"),
                        payload={"decision_id": take.get("id"),
                                 "error_type": type(e).__name__,
                                 "error": str(e)}, now=now)
                except Exception:
                    pass
        farm.ex(
            "UPDATE picker_executions SET ts=?, outcome=?, "
            "reason=?, pick_id=? WHERE decision_id=?",
            (now, outcome, reason, pick_id, take["id"]))
        counts[outcome] = counts.get(outcome, 0) + 1
        details.append({"decision_id": take["id"],
                        "platform": take.get("platform"),
                        "market_key": take.get("market_key"),
                        "outcome": outcome, "reason": reason,
                        "pick_id": pick_id})
    return {"stopped": False, "details": details, **counts}


# ------------------------------------------------------------------
# Level 3 -- each pick's own team.
# ------------------------------------------------------------------

class PickTeam:
    """The team for ONE pick. It watches the market for that
    trade and manages it: still good (hold), cannot be judged on
    fresh data (pause), or should back out / take its planned
    profit (exit). What 'good' means comes from the pick's own
    plan and its platform: Kalshi watches run the pick chain's
    per-pick monitor for this pick only; other platforms are
    judged here from the platform analyzer's fresh analysis of
    the pick's market against the pick's own plan."""

    def __init__(self, farm, pick):
        self.farm = farm
        self.pick = pick
        self.platform = LANE_PLATFORM.get(pick.get("lane"),
                                          pick.get("lane"))
        self.kind = pick.get("rule") or pick.get("lane")
        ensure_schema(farm)
        farm.ex("INSERT OR IGNORE INTO pick_teams(pick_id, platform,"
                " kind, created_ts, state) VALUES(?,?,?,?,?)",
                (pick["id"], self.platform, self.kind,
                 pick.get("created") or time.time(), "watching"))

    def record(self, decision, reason, numbers=None, now=None):
        now = time.time() if now is None else now
        self.farm.ex("INSERT INTO pick_team_checks(pick_id, ts,"
                     " decision, reason, numbers_json) "
                     "VALUES(?,?,?,?,?)",
                     (self.pick["id"], now, decision, reason,
                      json.dumps(numbers or {}, default=str)))
        if decision in ("exit", "settled"):
            self.farm.ex("UPDATE pick_teams SET state=? WHERE "
                         "pick_id=?", (decision, self.pick["id"]))
        return {"pick_id": self.pick["id"], "decision": decision,
                "reason": reason}

    def watch_kalshi(self, chain, snap, window, book, now,
                     timeframe=None):
        """This pick's Kalshi watch: the chain's monitor, run for
        this one pick only, with the outcome recorded as this
        team's check."""
        try:
            out = chain.monitor_one(snap, window, book, now,
                                    asset="BTC", timeframe=timeframe,
                                    only_id=self.pick["id"])
        except TypeError:
            out = chain.monitor_one(snap, window, book, now,
                                    asset="BTC", timeframe=timeframe)
        decision = out[0][1].lower() if out else "hold"
        return self.record(
            decision,
            "Kalshi pick team watch on the fresh book for %s: %s."
            % (self.pick.get("symbol"), decision), {"out": out}, now)

    def watch_saved(self, now=None):
        """Judge this pick from saved data only: the platform
        analyzer's fresh analysis of its market vs the pick's own
        plan (stop chance / profit / loss marks already on the
        pick). Used for Polymarket and coin picks between their
        lanes' own per-pick monitors, and for any platform added
        later."""
        now = time.time() if now is None else now
        pick = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                             (self.pick["id"],)) or self.pick
        if pick.get("state") != "open":
            return self.record("settled", "This pick is no longer "
                               "open; its team stands down.",
                               {"state": pick.get("state")}, now)
        try:
            plan = json.loads(pick.get("plan") or "{}")
        except Exception:
            plan = {}
        analysis = AnalyzerTeam(self.farm, self.platform).latest(
            pick.get("symbol"), now) if self.platform in PLATFORMS \
            else None
        if analysis is None:
            return self.record(
                "pause", "No fresh analysis of %s from the %s "
                "analyzer team, so this pick's team judges nothing "
                "on stale data." % (pick.get("symbol"),
                                    self.platform),
                {"symbol": pick.get("symbol")}, now)
        prob = analysis.get("calibrated_prob")
        if prob is None:
            prob = analysis.get("market_prob")
        stop_chance = plan.get("stop_chance")
        if prob is not None and stop_chance is not None \
                and prob <= stop_chance:
            return self.record(
                "exit_advised",
                "The %s analyzer's fresh chance %.3f is at or "
                "below this pick's own stop chance %.3f; its lane's "
                "planned exit path decides the sale."
                % (self.platform, prob, stop_chance),
                {"prob": prob, "stop_chance": stop_chance}, now)
        return self.record(
            "hold", "Still good on the %s analyzer's fresh "
            "analysis (chance %s); this pick's team keeps watching."
            % (self.platform,
               ("%.3f" % prob) if prob is not None else "unpriced"),
            {"prob": prob}, now)


def ensure_pick_teams(farm, now=None):
    """Every open pick gets its own team. Called by the
    coordinator cycle, so a pick made by any lane is teamed from
    the next cycle at the latest."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    made = 0
    for r in farm.q("SELECT * FROM dynamic_picks WHERE state='open'"):
        before = farm.one("SELECT pick_id FROM pick_teams WHERE "
                          "pick_id=?", (r["id"],))
        PickTeam(farm, r)
        if not before:
            made += 1
    return made


# ------------------------------------------------------------------
# The cycles that run the flow.
# ------------------------------------------------------------------

def _locked_error(e):
    """The same locked/busy test Farm.ex uses: the error text is
    all SQLite gives back for a held writer or a stale snapshot."""
    msg = str(e).lower()
    return "locked" in msg or "busy" in msg


def coordinator_cycle(farm, now=None):
    """One full coordinator pass: compile (all platforms, all
    trades) -> distribute (analyzer teams + pickers + history
    crew) -> each platform's analyzer team refreshes its analyses
    from the distribution and its own saved data -> every open
    pick has its own team. Throttled so the app window and the
    watcher can both call it and only one pass runs per minute.
    Returns the compilation, or {'skipped': ...}.

    Stale-snapshot recovery (v2.4.11): the records keeper works
    from its OWN Farm and connection (watcher._records_loop), so
    its commits are not serialized with this connection. When a
    keeper commit lands while this pass is reading, the snapshot
    this connection is compiling from goes stale and the pass's
    next write fails SQLITE_BUSY_SNAPSHOT ("database is
    locked") at once -- busy_timeout never applies to it, and
    Farm.ex cannot retry a write inside a transaction it does
    not own (see the note on Farm.ex). The transaction is
    doomed, but the pass is not: this cycle rolls the doomed
    transaction back and runs the pass ONCE more from the fresh
    snapshot. One retry is the whole bound -- the rollback
    guarantees the retry starts from the newest committed
    snapshot, so a second failure needs a second, independent
    collision inside the retry's own window; if that happens the
    error surfaces exactly as it always has (the caller records
    it as this cycle's coordinator error) and the next minute's
    cycle is the standing backstop. The retry, its recovery and
    its failure are all written to the process-event record, and
    a recovered pass carries 'snapshot_recovery' in its result,
    so the recovery is visible, never silent."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    try:
        last = float(farm.get_setting("coord_last_compile", "")
                     or 0)
    except Exception:
        last = 0.0
    if now - last < COMPILE_THROTTLE:
        return {"skipped": "the coordinator compiled %.0fs ago; "
                           "its snapshot is still the live one"
                           % (now - last)}
    try:
        return _coordinator_pass(farm, now)
    except sqlite3.OperationalError as e:
        if not _locked_error(e):
            raise
        first_error = "%s: %s" % (type(e).__name__, e)
        # The failed pass may have committed part of its work
        # before the doomed write (each Farm.ex write commits on
        # its own); those rows stay on the record, and the retry
        # compiles a fresh compilation of its own rather than
        # pretending the partial one never happened.
        try:
            farm.db.rollback()
        except Exception:
            pass
        try:
            record_process_event(
                farm, "coordinator_cycle.snapshot_retry", "retrying",
                "The coordinator pass hit a stale snapshot "
                "(%s): a commit from the records keeper's own "
                "connection landed inside the compile window, so "
                "the pass's write could not upgrade its read "
                "snapshot. The doomed transaction was rolled "
                "back and the pass is running once more from "
                "the fresh snapshot." % first_error,
                payload={"error": first_error, "attempt": 1},
                now=now)
        except Exception:
            pass
        try:
            result = _coordinator_pass(farm, now)
        except sqlite3.OperationalError as e2:
            if _locked_error(e2):
                # The retry's transaction is doomed the same way
                # the first attempt's was; end it before writing
                # the failure record, or the record's own write
                # faces the same stale snapshot and the failure
                # goes unrecorded exactly when it matters.
                try:
                    farm.db.rollback()
                except Exception:
                    pass
                try:
                    record_process_event(
                        farm, "coordinator_cycle.snapshot_retry",
                        "failed",
                        "The coordinator pass hit a stale "
                        "snapshot again on its fresh-snapshot "
                        "retry (%s: %s). The failure is NOT "
                        "hidden: it surfaces as this cycle's "
                        "coordinator error, exactly as it did "
                        "before v2.4.11, and the next cycle tries "
                        "again." % (type(e2).__name__, e2),
                        payload={"error": "%s: %s"
                                          % (type(e2).__name__, e2),
                                 "attempt": 2,
                                 "first_error": first_error},
                        now=now)
                except Exception:
                    pass
            raise
        result["snapshot_recovery"] = {
            "error": first_error, "attempts": 2,
            "basis": "the first pass's snapshot went stale under "
                     "a records-keeper commit; the pass was "
                     "rolled back and re-run once from the fresh "
                     "snapshot"}
        try:
            record_process_event(
                farm, "coordinator_cycle.snapshot_retry",
                "recovered",
                "The coordinator pass recovered on its "
                "fresh-snapshot retry after the stale-snapshot "
                "failure (%s). The compilation in this cycle's "
                "result is the retry's, compiled from the "
                "newest committed record." % first_error,
                payload={"error": first_error, "attempt": 2,
                         "compilation_id":
                             result.get("compilation_id")},
                now=now)
        except Exception:
            pass
        return result


def _coordinator_pass(farm, now):
    """The pass itself, exactly as coordinator_cycle ran it
    before v2.4.11: throttle stamp, compile, distribute, refresh,
    decide, execute, team. coordinator_cycle owns the throttle
    decision and the stale-snapshot recovery around it."""
    farm.set_setting("coord_last_compile", str(now))
    compiler = CoordinatorCompiler(farm)
    compilation = compiler.compile(now)
    distributed = compiler.distribute(compilation, now)
    analyses = {}
    for p in PLATFORMS:
        try:
            analyses[p] = AnalyzerTeam(farm, p).refresh(now)
        except Exception as e:
            analyses[p] = {"error": "%s: %s" % (type(e).__name__, e)}
            try:
                record_process_event(
                    farm, "coordinator_cycle.analyzer_refresh", "error",
                    "The %s analyzer team's refresh failed in the "
                    "coordinator cycle: %s: %s. Its stored analyses were "
                    "not refreshed this cycle; pickers can only use a "
                    "still-fresh earlier analysis or record a wait."
                    % (p, type(e).__name__, e), platform=p,
                    payload={"error_type": type(e).__name__,
                             "error": str(e)}, now=now)
            except Exception:
                pass
    # Each platform's PICKER team now decides, from the fresh
    # distribution and the analyzer's stored analyses: one
    # recorded decision per analyzed market (take/skip). Turning
    # a take into a paper trade stays the lane's execution step,
    # re-judged on the real book at fill time.
    decisions = {}
    for p in PLATFORMS:
        try:
            picker = PickerTeam(farm, p)
            rows = farm.q("SELECT market_key FROM platform_analyses "
                          "WHERE platform=? ORDER BY ts DESC "
                          "LIMIT 5", (p,))
            decisions[p] = [picker.decide(r["market_key"], now)
                            for r in rows]
        except Exception as e:
            decisions[p] = {"error": "%s: %s" % (type(e).__name__, e)}
            try:
                record_process_event(
                    farm, "coordinator_cycle.picker_decisions", "error",
                    "The %s picker team's decision pass failed in the "
                    "coordinator cycle: %s: %s. No picker decision was "
                    "invented for this platform in this cycle."
                    % (p, type(e).__name__, e), platform=p,
                    payload={"error_type": type(e).__name__,
                             "error": str(e)}, now=now)
            except Exception:
                pass
    # The lane execution step (D1, 2026-12-20): this cycle's
    # takes -- and any earlier take still unexecuted and still
    # fresh -- are handed to their lanes now, on this cycle's
    # trigger. Each lane re-judges its take on the current real
    # book after fees at the edge analyst's bar; the outcome is
    # recorded in picker_executions, once per decision.
    try:
        executions = execute_picker_takes(farm, now)
    except Exception as e:
        executions = {"error": "%s: %s" % (type(e).__name__, e)}
        try:
            record_process_event(
                farm, "coordinator_cycle.picker_execution", "error",
                "The lane execution step for picker takes failed "
                "in the coordinator cycle: %s: %s. No take was "
                "marked executed; unexecuted takes stay on the "
                "record for the next cycle."
                % (type(e).__name__, e),
                payload={"error_type": type(e).__name__,
                         "error": str(e)}, now=now)
        except Exception:
            pass
    teams = ensure_pick_teams(farm, now)
    # Every non-Kalshi open pick's own team judges it on this
    # cycle from the analyzer's fresh analysis (Kalshi pick teams
    # watch on the real book in the monitor path instead).
    checks = 0
    for r in farm.q("SELECT * FROM dynamic_picks WHERE state='open' "
                    "AND lane NOT IN ('kalshi','shadow-kalshi')"):
        try:
            PickTeam(farm, r).watch_saved(now)
            checks += 1
        except Exception as exc:
            try:
                record_process_event(
                    farm, "coordinator_cycle.pick_team_watch", "error",
                    "Pick %s's own team could not complete its saved-data "
                    "watch in this coordinator cycle: %s: %s. The pick "
                    "was not judged on partial work; the failure and the "
                    "pick it belongs to are recorded here."
                    % (r.get("id"), type(exc).__name__, exc),
                    platform=LANE_PLATFORM.get(r.get("lane"), r.get("lane")),
                    market_key=r.get("symbol"),
                    payload={"pick_id": r.get("id"),
                             "error_type": type(exc).__name__,
                             "error": str(exc)}, now=now)
            except Exception:
                pass
    return {"compilation_id": compilation["id"],
            "picker_decisions": decisions,
            "picker_executions": executions,
            "pick_team_checks": checks,
            "summary": compilation["summary"],
            "distributions": distributed, "analyses": analyses,
            "new_pick_teams": teams}


def history_cycle(farm, now=None):
    """The HISTORY/RECORDS crew's own pass: analyze history,
    logs, reports and records; feed corrections back (learning
    adjustments, calibration reviews, the library, the predictor
    fit). It never picks and never analyzes a live market.

    Its trigger is an EVENT, not the clock (events.py): the
    moment new graded evidence lands -- a pick settles, a
    grading completes -- an evidence alert fires, and the next
    records pass runs this crew on that event with every
    analyst's throttle bypassed, in the same pass that sees
    the event. HISTORY_THROTTLE survives only as the named
    backstop: it catches evidence that arrived without an
    event. A trade finish still never runs this pass itself;
    it fires the alert, and the crew -- woken on the alert --
    does the work."""
    now = time.time() if now is None else now
    from . import events
    evidence_ts = events.pending_evidence_ts(farm)
    try:
        last = float(farm.get_setting("history_last_cycle", "")
                     or 0)
    except Exception:
        last = 0.0
    if evidence_ts is None and now - last < HISTORY_THROTTLE:
        return {"skipped": "the history crew ran %.0fs ago and "
                           "no new graded evidence has landed "
                           "since" % (now - last)}
    trigger = ("evidence_event" if evidence_ts is not None
               else "backstop_timer")
    farm.set_setting("history_last_cycle", str(now))
    out = {"ran": True, "ts": now, "trigger": trigger,
           "evidence_ts": evidence_ts}
    forced = evidence_ts is not None

    def _record_error(process, exc):
        reason = ("The history/records crew's %s step failed: %s: %s. "
                  "That step made no correction this pass; the failure "
                  "is recorded here instead of only being returned to a "
                  "caller that may not save it."
                  % (process, type(exc).__name__, exc))
        try:
            record_process_event(
                farm, "history_cycle." + process, "error", reason,
                payload={"error_type": type(exc).__name__,
                         "error": str(exc)}, now=now)
        except Exception:
            pass
        return "%s: %s" % (type(exc).__name__, exc)

    try:
        from .learning import learning_cycle, run_librarian
        out["learning"] = learning_cycle(farm, now)
        # The Librarian's own 10-minute throttle is a backstop
        # like the analysts': on an evidence event the pass
        # forces it, so it is not the one worker left waiting
        # on a clock while the rest of the crew runs.
        out["librarian"] = run_librarian(farm, now, force=forced)
    except Exception as e:
        out["error"] = _record_error("learning_and_librarian", e)
    try:
        from . import allocation
        out["allocation"] = allocation.review_all(
            farm, now, force=forced)
    except Exception as e:
        out["allocation_error"] = _record_error("allocation_review", e)
    try:
        from . import edge
        out["edge"] = edge.review_all(farm, now, force=forced)
    except Exception as e:
        out["edge_error"] = _record_error("edge_review", e)
    try:
        from . import governor
        out["governor"] = governor.review_all(
            farm, now, force=forced)
    except Exception as e:
        out["governor_error"] = _record_error("governor_review", e)
    try:
        from . import packet_learning
        out["packet_counters"] = packet_learning.review_all(
            farm, now)
    except Exception as e:
        out["packet_counter_error"] = _record_error(
            "packet_counter_review", e)
    try:
        # The campaign-family evidence (the Test A engine
        # record) enters the book on this pass, the way the
        # packets do: registered and recorded once, then read
        # by the opening path.  A farm whose pass has not run
        # since the evidence shipped simply has no family
        # record yet and judges as it did before.
        from . import family_evidence
        out["family_evidence"] = \
            family_evidence.ensure_family_evidence(farm, now)
    except Exception as e:
        out["family_evidence_error"] = _record_error(
            "family_evidence", e)
    if evidence_ts is not None:
        # Consume only the evidence this pass was triggered by;
        # anything that lands later stays pending and triggers
        # the next pass on its own event. Consumption happens
        # after every crew step above (learning, allocation,
        # edge, governor, packet counters) has run on it.
        events.mark_evidence_handled(farm, evidence_ts)
    error_keys = [k for k in out if k == "error" or k.endswith("_error")]
    try:
        record_process_event(
            farm, "history_cycle", "completed_with_errors" if error_keys
            else "completed",
            ("History/records pass finished with recorded failures in: "
             + ", ".join(error_keys) + ".") if error_keys else
            "History/records pass finished: learning, allocation, edge "
            "and governor reviews each ran or recorded why they did not.",
            payload={"error_keys": error_keys, "trigger": trigger,
                     "evidence_ts": evidence_ts}, now=now)
    except Exception:
        pass
    return out


def architecture_status(farm, now=None):
    """Plain status for the Accounts screen: what the coordinator
    last compiled, what it distributed, how fresh each platform
    analyzer's data is, and how many picks have their own team."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    comp = farm.one("SELECT * FROM coord_compilations ORDER BY ts "
                    "DESC LIMIT 1")
    lines = []
    if comp:
        lines.append("Coordinator: %s" % comp.get("summary"))
        n = farm.one("SELECT COUNT(*) n FROM coord_distributions "
                     "WHERE compilation_id=?", (comp["id"],))
        lines.append("Distributed to %d places: every platform's "
                     "analyzer team and picker, plus the history/"
                     "records crew." % ((n or {}).get("n") or 0))
    else:
        lines.append("Coordinator: no compiled snapshot yet.")
    for p in PLATFORMS:
        row = farm.one("SELECT COUNT(*) n, MAX(ts) mt FROM "
                       "platform_analyses WHERE platform=?", (p,))
        n, mt = (row or {}).get("n") or 0, (row or {}).get("mt")
        lines.append("%s team: analyzer holds %d market analyses%s; "
                     "its picker decides only from those plus the "
                     "coordinator's snapshot."
                     % (p.capitalize(), n,
                        (" (fresh %.0fs ago)" % (now - mt)) if mt
                        else ""))
    teams = farm.one("SELECT COUNT(*) n FROM pick_teams t JOIN "
                     "dynamic_picks d ON d.id=t.pick_id "
                     "WHERE d.state='open'")
    lines.append("Pick teams: %d open picks, each with its own "
                 "team watching it." % ((teams or {}).get("n") or 0))
    return lines
