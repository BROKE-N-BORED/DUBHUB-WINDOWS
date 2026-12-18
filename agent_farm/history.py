"""Downloaded Kalshi history for the fast and longer BTC lengths.

The 15-minute download in trading.py is unchanged. This is the same
honesty for the other real directional BTC lengths (the 5-minute
series and the above/below series whose events run an hour, about a
day, about a week, or whatever Kalshi actually lists): settled
events, their real 1-minute Yes/No prices lined up with Coinbase
BTC 1-minute closes, and one calibration chance per event per
time-left band, precomputed here so the minute poll never replays
downloaded history to judge one pick. Paper only; public read-only
endpoints through the hive's one shared paced getter, so every call
shares the 2-second Kalshi lane and the saved 429 pause.

How a chance is rebuilt, and what is not claimed:

* An event's strike ladder is fetched whole (Kalshi documents
  /markets filtered only by event_ticker as unpaged). A settled
  page of the whole series can hold only the far strikes of a few
  events -- the live record's first settled page was 300 markets,
  every one "no" -- and calibrating on that would be calibrating
  on the page, not the market.
* At each stated time left, the strike nearest the BTC close at
  that minute is the one judged, because that is the market the
  live scout picks. The choice reads the spot and the targets
  only: never the result, the expiration value, or a later price.
  If that strike's minute candle is missing or degenerate the
  band is a recorded gap, never a substitute strike chosen after
  seeing the quotes.
* The chance is the live model itself -- fair_probability() on
  realized_vol() over the 24 hours ending at the decision minute
  -- with one declared difference: the spot is the Coinbase
  1-minute close, where live recording uses the median of three
  feeds, and settlement is the official 60-second average either
  way. The outcome joins only at its settlement time, and
  calibration_records() cuts every list at the caller's moment.
* One chance per event per band. A hundred strikes of one event
  are one outcome, not a hundred proofs, and the bands of one
  event are correlated evidence, as the calibration summary says.
  A near-the-money chance is also what this measures: it corrects
  the model where the live scout actually judges it, and says
  little about far strikes nobody here trades.

Work is a bounded, resumable slice, never part of the minute poll:
a request budget, a time budget, every page, event and candle
chunk saved before the next is asked for, and a 429 (or a saved
pause, or Emergency Stop) stops the slice with no further request.
Markets settled before Kalshi's historical cutoff are not
discovered here -- the archived list has no time filter -- so the
horizon is recent history, said plainly in the status; a known
ticker that has been archived still falls back to the historical
candlestick endpoint.
"""
import json
import time

from .picks import timeframe_info
from .trading import (FAST_SERIES, LONGER_SERIES, STOP_TEXT,
                      PublicDataError, candle_close, fair_probability,
                      fnum, realized_vol, time_left_bucket)

# Settlement-time segments, sized so one segment of a series is a
# page or two: the above/below series settles a whole strike ladder
# an hour, the 5-minute series one market at a time.
SEGMENT_SECONDS = {LONGER_SERIES: 6 * 3600, FAST_SERIES: 86400}
# A month of hour, day and week events is a few hundred events; a
# month of 5-minute events is over eight thousand, for a record
# three days already fills many times over. A caller may ask for
# more, and the horizon then extends.
DEFAULT_DAYS = {LONGER_SERIES: 30, FAST_SERIES: 3}
SLICE_INTERVAL_SECONDS = 600     # a due background slice, at most
FORWARD_GAP_SECONDS = 3600       # catch up new settlements hourly
PAGE_LIMIT = 1000                # Kalshi's own /markets maximum
# Batch candles: at most 10,000 periods counting the whole span for
# every ticker, and one market's endpoint at most 5,000. Chunks stay
# under both, so a fallback never needs a second split.
BATCH_PERIODS = 9000
CHUNK_MINUTES = 4500

SCHEMA = """
CREATE TABLE IF NOT EXISTS kalshi_history_state(
 series TEXT PRIMARY KEY, covered_start REAL, covered_end REAL,
 segment_start REAL, segment_end REAL, cursor TEXT DEFAULT '',
 updated REAL);
CREATE TABLE IF NOT EXISTS kalshi_history_events(
 event_ticker TEXT PRIMARY KEY, series TEXT, open_ts REAL,
 close_ts REAL, timeframe TEXT, state TEXT, markets INTEGER,
 selected TEXT DEFAULT '', next_candle_ts REAL, detail TEXT DEFAULT '',
 updated REAL);
CREATE INDEX IF NOT EXISTS kalshi_history_events_state
 ON kalshi_history_events(state, close_ts);
CREATE TABLE IF NOT EXISTS kalshi_history_candles(
 ticker TEXT, ts REAL, event_ticker TEXT, series TEXT,
 yes_bid REAL, yes_ask REAL, no_bid REAL, no_ask REAL,
 last_price REAL, btc_close REAL, seconds_left REAL, endpoint TEXT,
 PRIMARY KEY(ticker, ts));
CREATE TABLE IF NOT EXISTS kalshi_history_calibration(
 event_ticker TEXT, bucket TEXT, ticker TEXT, series TEXT,
 timeframe TEXT, ts REAL, outcome_ts REAL, seconds_left REAL,
 predicted_up REAL, outcome_up INTEGER, spot REAL, target REAL,
 volatility REAL, yes_bid REAL, yes_ask REAL,
 PRIMARY KEY(event_ticker, bucket));
CREATE TABLE IF NOT EXISTS kalshi_history_gaps(
 series TEXT, event_ticker TEXT, bucket TEXT, kind TEXT,
 ticker TEXT, detail TEXT, ts REAL,
 PRIMARY KEY(series, event_ticker, bucket, kind));
CREATE TABLE IF NOT EXISTS btc_minute_closes(
 ts REAL PRIMARY KEY, close REAL, source TEXT);
"""


def anchors(duration):
    """Seconds left to judge, one per time-left band this length
    really has. The broad bands get a middle moment, not an edge:
    an hour market at 30 minutes left, a day market at 12 hours,
    a week market at two days."""
    if not duration or duration <= 120:
        return []
    wanted = [60, 180, 420, 720, 1800]
    if duration > 3600 + 900:
        wanted.append(min(12 * 3600, duration - 900))
    if duration > 86400 + 3600:
        wanted.append(min(48 * 3600, duration - 3600))
    out, seen = [], set()
    for left in wanted:
        bucket = time_left_bucket(left)
        if 60 <= left < duration and bucket not in seen:
            seen.add(bucket)
            out.append(int(left))
    return sorted(out)


class _Yield(Exception):
    """The slice budget is spent; everything finished is saved."""


class KalshiHistory:
    def __init__(self, hive):
        self.hive, self.farm = hive, hive.farm
        self._monotonic = time.monotonic
        self._slice = None
        with self.farm.lock:
            self.farm.db.executescript(SCHEMA)
            self.farm.db.commit()

    # -- small record helpers -------------------------------------------
    def _gap(self, series, event, bucket, kind, detail, now, ticker=""):
        self.farm.ex(
            "INSERT OR REPLACE INTO kalshi_history_gaps(series,"
            "event_ticker,bucket,kind,ticker,detail,ts) "
            "VALUES(?,?,?,?,?,?,?)",
            (series, event or "", bucket or "", kind, ticker or "",
             detail, now))

    def _state(self, series):
        return self.farm.one(
            "SELECT * FROM kalshi_history_state WHERE series=?",
            (series,))

    def _save_state(self, series, now, **fields):
        row = dict(self._state(series) or {"series": series,
                                           "cursor": ""})
        row.update(fields, series=series, updated=now)
        cols = ("series", "covered_start", "covered_end",
                "segment_start", "segment_end", "cursor", "updated")
        self.farm.ex(
            "INSERT OR REPLACE INTO kalshi_history_state(%s) "
            "VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
            [row.get(c) for c in cols])
        return row

    def _save_event(self, event, now, **fields):
        row = dict(event)
        row.update(fields, updated=now)
        cols = ("event_ticker", "series", "open_ts", "close_ts",
                "timeframe", "state", "markets", "selected",
                "next_candle_ts", "detail", "updated")
        self.farm.ex(
            "INSERT OR REPLACE INTO kalshi_history_events(%s) "
            "VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
            [row.get(c) for c in cols])
        return row

    # -- BTC 1-minute closes, downloaded once and kept ------------------
    def btc_closes(self, start, end):
        """Coinbase closes for [start, end], keyed by the minute they
        close. Saved closes and the 15-minute download's own
        historical closes are read first; only real missing
        stretches are asked for, so overlapping events never
        re-download the same day. A minute Coinbase does not serve
        stays missing, never interpolated."""
        start, end = int(start), int(end)
        closes = {}
        for r in self.farm.q(
                "SELECT ts,close FROM btc_minute_closes "
                "WHERE ts>=? AND ts<=?", (start, end)):
            closes[int(r["ts"])] = r["close"]
        for r in self.farm.q(
                "SELECT ts,standin FROM kalshi_snapshots "
                "WHERE source='historical' AND ts>=? AND ts<=? "
                "AND standin IS NOT NULL", (start, end)):
            closes.setdefault(int(r["ts"]), r["standin"])
        first = start if start % 60 == 0 else start - start % 60 + 60
        missing = [t for t in range(first, end + 1, 60)
                   if t not in closes]
        groups = []
        for t in missing:      # one download per real stretch
            if groups and t - groups[-1][-1] <= 6 * 3600:
                groups[-1].append(t)
            else:
                groups.append([t])
        for group in groups:
            # Four hours a call, the feed's own chunk, asked for one
            # at a time so a slice deadline is honoured between
            # calls: a day of missing closes can never ride one
            # Kalshi request past the budget the caller gave this
            # slice. Chunks already saved stay saved, the event is
            # not marked done, and the next slice resumes it.
            at = group[0] - 60
            while at < group[-1]:
                if self._slice and self._monotonic() >= \
                        self._slice["deadline"]:
                    raise _Yield()
                chunk_end = min(at + 240 * 60, group[-1])
                got = self.hive.client.coinbase_closes(at, chunk_end)
                rows = [(t, c) for t, c in got.items()
                        if start <= t <= end and c]
                if rows:
                    with self.farm.lock:
                        self.farm.db.executemany(
                            "INSERT OR IGNORE INTO btc_minute_closes"
                            "(ts,close,source) VALUES(?,?,'Coinbase')",
                            rows)
                        self.farm.db.commit()
                closes.update(dict(rows))
                at = chunk_end
        return closes

    # -- one bounded slice ------------------------------------------------
    def backfill_slice(self, now=None, days=None,
                       max_kalshi_requests=8, budget_seconds=40,
                       series_list=None):
        """At most this many Kalshi requests and about this many
        seconds, then yield. Pending events first (their candles are
        the point), then new settlements, then older history back to
        the horizon. A saved 429 pause or Emergency Stop makes zero
        requests; a fresh 429 stops the slice where it stands."""
        now = time.time() if now is None else now
        out = {"kalshi_requests": 0, "pages": 0, "events_found": 0,
               "events_done": 0, "candles": 0, "records": 0,
               "gaps": 0, "paused": False, "stopped": False,
               "up_to_date": False, "error": "", "detail": ""}
        if self.hive.is_stopped():
            out.update(stopped=True, detail=STOP_TEXT + " History "
                       "downloads wait until you resume; saved history "
                       "still calibrates picks.")
            return out
        pause = self.hive.rate_limit_state(now)
        if pause["paused"]:
            out.update(paused=True, detail=pause["text"])
            return out
        self._slice = {"out": out, "now": now,
                       "left": int(max_kalshi_requests),
                       "deadline": self._monotonic() + budget_seconds}
        if series_list:
            series_list = list(series_list)
        else:
            # Alternate who goes first, saved across processes, so
            # the longer backlog can never starve the fast length
            # (or the other way round) slice after slice.
            turn = int(fnum(self.farm.get_setting(
                "trading_history_turn", "")) or 0)
            self.farm.set_setting("trading_history_turn", str(turn + 1))
            series_list = [LONGER_SERIES, FAST_SERIES]
            if turn % 2:
                series_list.reverse()
        try:
            while True:
                event = self.farm.one(
                    "SELECT * FROM kalshi_history_events "
                    "WHERE state!='done' AND series IN (%s) "
                    "ORDER BY series=? DESC, close_ts DESC LIMIT 1"
                    % ",".join("?" * len(series_list)),
                    series_list + [series_list[0]])
                if event:
                    self._event_step(event)
                    continue
                if not any(self._discover(s, now, days)
                           for s in series_list):
                    out["up_to_date"] = True
                    break
        except _Yield:
            pass
        except PublicDataError as e:
            waiting = any(x in str(e).lower() for x in
                          ("budget", "waiting", "allowance"))
            out["paused" if e.rate_limited or waiting else "error"] = \
                True if e.rate_limited or waiting else str(e)
            out["budget_waiting"] = waiting
            out["detail"] = str(e)
        except Exception as e:   # saved work stays; next slice resumes
            out["error"] = out["detail"] = (
                "The history slice stopped (%s: %s). Everything "
                "finished is saved and the next slice resumes there."
                % (type(e).__name__, e))
        self._slice = None
        self.farm.set_setting("trading_history_attempt_ts",
                              repr(float(now)))
        if not out["error"] and not out["paused"]:
            self.farm.set_setting("trading_history_slice_ts",
                                  repr(float(now)))
        if not out["detail"]:
            out["detail"] = (
                "Longer and fast history: %d event(s) finished, %d "
                "minute prices, %d calibration chance(s), %d gap(s) "
                "said plainly, in %d paced Kalshi request(s).%s"
                % (out["events_done"], out["candles"], out["records"],
                   out["gaps"], out["kalshi_requests"],
                   " Up to date back to the horizon."
                   if out["up_to_date"] else " More is queued; the "
                   "next slice carries on."))
        self.hive.heartbeat(
            "kalshi-history",
            "paused" if out["paused"] else "error" if out["error"]
            else "ok", out["detail"],
            {k: out[k] for k in ("kalshi_requests", "events_done",
                                 "candles", "records", "gaps",
                                 "up_to_date")},
            now=now, ok=not (out["paused"] or out["error"]))
        return out

    def due_slice(self, now=None, **kw):
        """The background hook: one bounded slice at most every ten
        minutes, called outside the minute poll. Not due, stopped or
        paused means no requests at all."""
        now = time.time() if now is None else now
        last = fnum(self.farm.get_setting(
            "trading_history_slice_ts", "")) or 0
        if 0 <= now - last < SLICE_INTERVAL_SECONDS:
            return {"kalshi_requests": 0, "skipped": True,
                    "detail": "Longer history finished under ten "
                              "minutes ago, so no requests were made."}
        attempt = fnum(self.farm.get_setting(
            "trading_history_attempt_ts", "")) or 0
        if 0 <= now - attempt < 60:
            return {"kalshi_requests": 0, "skipped": True,
                    "detail": "History just tried; it tries again "
                              "in about a minute."}
        return self.backfill_slice(now=now, **kw)

    def _request(self, cost=1):
        """Spend from the slice budget before a Kalshi call. The
        saved pause is re-read, so a 429 earned by the recording
        poll between slices binds this process too."""
        s = self._slice
        pause = self.hive.rate_limit_state(s["now"])
        if pause["paused"]:
            raise PublicDataError(pause["text"], rate_limited=True,
                                  resume_ts=pause["resume_ts"])
        if self.hive.is_stopped():
            raise PublicDataError(STOP_TEXT)
        if s["left"] < cost or self._monotonic() > s["deadline"]:
            raise _Yield()
        s["left"] -= cost
        s["out"]["kalshi_requests"] += cost

    # -- discovery: settlement-time segments, cursor saved --------------
    def _discover(self, series, now, days):
        """One settled page of this series, or False when there is
        nothing to ask for. Segments are settlement time, the filter
        Kalshi pairs with status=settled; an event found on any page
        is fetched whole later, so a boundary can never truncate a
        strike ladder."""
        state = self._state(series)
        segment = SEGMENT_SECONDS.get(series, 6 * 3600)
        horizon = now - float(days if days is not None
                              else DEFAULT_DAYS.get(series, 30)) * 86400
        if not state or state.get("segment_start") is None:
            covered_start = (state or {}).get("covered_start")
            covered_end = (state or {}).get("covered_end")
            if covered_end is not None \
                    and now - covered_end >= FORWARD_GAP_SECONDS:
                start, end = covered_end, min(now, covered_end + segment)
            elif covered_start is not None and covered_start > horizon:
                start = max(horizon, covered_start - segment)
                end = covered_start
            elif covered_start is None:
                start, end = max(horizon, now - segment), now
            else:
                return False
            state = self._save_state(series, now, segment_start=start,
                                     segment_end=end, cursor="")
        self._request()
        data = self.hive.client.markets_series(
            series, "settled", limit=PAGE_LIMIT,
            cursor=state.get("cursor") or "",
            min_settled_ts=state["segment_start"],
            max_settled_ts=state["segment_end"])
        out = self._slice["out"]
        out["pages"] += 1
        rows = self.hive._store_scout_markets(
            data.get("markets") or [], series, now, source="settled")
        for r in rows:
            if r.get("result") not in ("yes", "no") \
                    or not r.get("event_ticker") \
                    or not r.get("open_ts") or not r.get("close_ts") \
                    or not self.hive._directional(r):
                continue
            duration = r["close_ts"] - r["open_ts"]
            cur = self.farm.one(
                "SELECT event_ticker FROM kalshi_history_events "
                "WHERE event_ticker=?", (r["event_ticker"],))
            if cur:
                continue
            self._save_event(
                {"event_ticker": r["event_ticker"], "series": series,
                 "open_ts": r["open_ts"], "close_ts": r["close_ts"],
                 "timeframe": timeframe_info(seconds=duration)[0],
                 "state": "pending", "markets": None, "selected": "",
                 "next_candle_ts": None, "detail": ""}, now)
            out["events_found"] += 1
        cursor = data.get("cursor") or ""
        if cursor and cursor == (state.get("cursor") or ""):
            # Kalshi's docs warn a damaged cursor is ignored and the
            # first page returns forever. Say so and close the
            # segment instead of looping on the public feed.
            self._gap(series, "", "", "cursor",
                      "The settled page cursor repeated, so that "
                      "stretch was closed rather than asked for "
                      "forever; events already found are kept.", now)
            out["gaps"] += 1
            cursor = ""
        if cursor:
            self._save_state(series, now, cursor=cursor)
        else:
            start, end = state["segment_start"], state["segment_end"]
            covered_start = state.get("covered_start")
            covered_end = state.get("covered_end")
            self._save_state(
                series, now, segment_start=None, segment_end=None,
                cursor="",
                covered_start=start if covered_start is None
                else min(covered_start, start),
                covered_end=end if covered_end is None
                else max(covered_end, end))
        return True

    # -- one event: whole ladder, nearest strikes, candle chunks --------
    def _event_step(self, event):
        now = self._slice["now"]
        if event["state"] == "pending":
            self._select(event, now)
        else:
            self._candles_step(event, now)

    def _finish(self, event, now, detail):
        self._save_event(event, now, state="done", detail=detail)
        self._slice["out"]["events_done"] += 1

    def _select(self, event, now):
        self._request()
        data = self.hive.client.markets_event(event["event_ticker"])
        rows = self.hive._store_scout_markets(
            data.get("markets") or [], event["series"], now,
            source="settled")
        rows = [r for r in rows if r.get("result") in ("yes", "no")
                and self.hive._directional(r)
                and r.get("open_ts") == event["open_ts"]
                and r.get("close_ts") == event["close_ts"]]
        duration = event["close_ts"] - event["open_ts"]
        wanted = anchors(duration)
        if not rows or not wanted:
            why = ("No settled directional market with this event's "
                   "open and close came back, so nothing was guessed."
                   if not rows else
                   "This length has no time-left band to judge.")
            self._gap(event["series"], event["event_ticker"], "",
                      "no-markets", why, now)
            self._slice["out"]["gaps"] += 1
            return self._finish(event, now, why)
        first = event["close_ts"] - max(wanted)
        closes = self.btc_closes(first - 86400, event["close_ts"])
        selected = []
        for left in wanted:
            ts = int(event["close_ts"] - left)
            spot = closes.get(ts)
            if not spot:
                self._gap(event["series"], event["event_ticker"],
                          time_left_bucket(left), "no-btc",
                          "No Coinbase 1-minute close at the decision "
                          "minute, so that band was not judged.", now)
                self._slice["out"]["gaps"] += 1
                continue
            # Spot and targets only: the result is in the row and is
            # deliberately never read here.
            nearest = min(rows, key=lambda r: (abs(r["target"] - spot),
                                               r["ticker"]))
            selected.append({"bucket": time_left_bucket(left),
                             "seconds_left": left, "ts": ts,
                             "ticker": nearest["ticker"],
                             "target": nearest["target"], "spot": spot})
        if not selected:
            return self._finish(event, now,
                                "No decision minute had a BTC close.")
        self._save_event(event, now, state="candles",
                         markets=len(rows),
                         selected=json.dumps(selected),
                         next_candle_ts=event["open_ts"])

    def _candles_step(self, event, now):
        selected = json.loads(event["selected"] or "[]")
        tickers = sorted({s["ticker"] for s in selected})
        at = int(event["next_candle_ts"] or event["open_ts"])
        if at >= event["close_ts"]:
            return self._calibrate(event, selected, now)
        minutes = min(CHUNK_MINUTES, BATCH_PERIODS // max(1, len(tickers)))
        end = min(at + minutes * 60, int(event["close_ts"]))
        windows = [{"ticker": t, "open_ts": event["open_ts"],
                    "close_ts": event["close_ts"]} for t in tickers]
        self._request()
        fetched = self.hive.client.candlesticks_batch(
            windows, start_ts=at, end_ts=end)
        closes = self.btc_closes(at, end)
        for ticker in tickers:
            candles, endpoint = fetched.get(ticker) or [], "batch"
            if not candles:
                # Missing from the batch: the series endpoint, then
                # the archived one. Counted as both calls it may be;
                # no budget for it yields before the chunk is marked
                # done, so the fallback is never silently dropped.
                self._request(cost=2)
                candles, endpoint = self.hive.client.candlesticks(
                    ticker, at, end, series=event["series"])
            self._store_candles(event, ticker, candles, closes, endpoint)
        self._save_event(event, now, next_candle_ts=end)

    def _store_candles(self, event, ticker, candles, closes, endpoint):
        rows = []
        for candle in candles or []:
            ts = fnum(candle.get("end_period_ts"))
            if ts is None or not event["open_ts"] < ts <= event["close_ts"]:
                continue
            bid = candle_close(candle, "yes_bid")
            ask = candle_close(candle, "yes_ask")
            btc = closes.get(int(ts))
            if bid is None or ask is None or not 0 < bid < 1 \
                    or not 0 < ask < 1 or bid > ask or not btc:
                continue      # degenerate or unaligned: a gap, below
            last = candle_close(candle, "price")
            rows.append((ticker, ts, event["event_ticker"],
                         event["series"], bid, ask, round(1 - ask, 4),
                         round(1 - bid, 4),
                         last if last is not None and 0 < last < 1
                         else None, btc, event["close_ts"] - ts, endpoint))
        if rows:
            with self.farm.lock:
                self.farm.db.executemany(
                    "INSERT OR IGNORE INTO kalshi_history_candles"
                    "(ticker,ts,event_ticker,series,yes_bid,yes_ask,"
                    "no_bid,no_ask,last_price,btc_close,seconds_left,"
                    "endpoint) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                self.farm.db.commit()
            self._slice["out"]["candles"] += len(rows)

    def _calibrate(self, event, selected, now):
        """One chance per band, from the decision minute only. The
        outcome is read here, after the chance is built, and stamped
        at its settlement time for the caller's no-lookahead cut."""
        out = self._slice["out"]
        first = min(s["ts"] for s in selected)
        closes = self.btc_closes(first - 86400, event["close_ts"])
        made = 0
        for s in selected:
            candle = self.farm.one(
                "SELECT * FROM kalshi_history_candles "
                "WHERE ticker=? AND ts=?", (s["ticker"], s["ts"]))
            if not candle:
                self._gap(event["series"], event["event_ticker"],
                          s["bucket"], "no-candle",
                          "The nearest strike had no usable 1-minute "
                          "price at the decision minute (missing, "
                          "degenerate, or no BTC close); no other "
                          "strike was substituted.", now, s["ticker"])
                out["gaps"] += 1
                continue
            rows = [{"ts": t, "standin": c, "source": "historical"}
                    for t, c in sorted(closes.items())
                    if s["ts"] - 86400 <= t <= s["ts"]]
            vol, steps = realized_vol(rows)
            prob = fair_probability(s["spot"], s["target"],
                                    s["seconds_left"], vol)
            market = self.farm.one(
                "SELECT result,settlement_ts FROM scout_markets "
                "WHERE ticker=?", (s["ticker"],))
            if prob is None or not market \
                    or market["result"] not in ("yes", "no"):
                self._gap(event["series"], event["event_ticker"],
                          s["bucket"], "no-chance",
                          "Not enough BTC price steps before the "
                          "decision minute (%d), or no settled "
                          "result; no chance was invented." % steps,
                          now, s["ticker"])
                out["gaps"] += 1
                continue
            self.farm.ex(
                "INSERT OR REPLACE INTO kalshi_history_calibration"
                "(event_ticker,bucket,ticker,series,timeframe,ts,"
                "outcome_ts,seconds_left,predicted_up,outcome_up,spot,"
                "target,volatility,yes_bid,yes_ask) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (event["event_ticker"], s["bucket"], s["ticker"],
                 event["series"], event["timeframe"], s["ts"],
                 market["settlement_ts"] or event["close_ts"],
                 s["seconds_left"], prob,
                 1 if market["result"] == "yes" else 0, s["spot"],
                 s["target"], vol, candle["yes_bid"], candle["yes_ask"]))
            made += 1
        out["records"] += made
        self._finish(event, now,
                     "%d of %d time-left band(s) judged from real "
                     "minute prices; the rest are recorded gaps."
                     % (made, len(selected)))

    # -- what the screens and the coordinator read ------------------------
    def status(self):
        lengths = {}
        for r in self.farm.q(
                "SELECT timeframe,state,COUNT(*) c "
                "FROM kalshi_history_events GROUP BY timeframe,state"):
            lengths.setdefault(r["timeframe"], {})[r["state"]] = r["c"]
        for r in self.farm.q(
                "SELECT timeframe,bucket,COUNT(*) c "
                "FROM kalshi_history_calibration "
                "GROUP BY timeframe,bucket"):
            lengths.setdefault(r["timeframe"], {}).setdefault(
                "records", {})[r["bucket"]] = r["c"]
        one = lambda q: self.farm.one(q)["c"]
        return {
            "lengths": lengths,
            "candles": one("SELECT COUNT(*) c FROM kalshi_history_candles"),
            "records": one("SELECT COUNT(*) c "
                           "FROM kalshi_history_calibration"),
            "gaps": self.farm.q(
                "SELECT kind,COUNT(*) c FROM kalshi_history_gaps "
                "GROUP BY kind"),
            "queued": one("SELECT COUNT(*) c FROM kalshi_history_events "
                          "WHERE state!='done'"),
            "coverage": self.farm.q("SELECT * FROM kalshi_history_state"),
            "note": "Recent settled history only: markets settled "
                    "before Kalshi's historical cutoff have no time "
                    "filter to discover them by, and a band with no "
                    "real minute price is a gap, never a guess. One "
                    "chance per event per time-left band, the strike "
                    "nearest the spot then."}
