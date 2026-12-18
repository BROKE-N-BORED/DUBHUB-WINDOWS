"""The maker lane and the cross-platform gap scan, between polls.

Paper simulation only, and honest about what a simulation is:
quotes are posted on paper against REAL saved books, and a quote
fills only when a later real saved book crosses it with shown
depth (maker.fills_from_book_cross -- basis 'book cross' on
every fill). No trade-print tape is saved for these markets, so
no fill ever claims the stronger 'trade print' basis. Positions
live in this lane's own simulation ledger (maker_positions) and
settle from the real recorded results; they are NOT counted in
the paper account, because a crossed book shows someone would
trade there, not that a fill happened -- counting simulated
crosses as account trades would fake execution. The lane's
record is its proof record: quotes, fills, settlements, graded
like every other lane's.

The cross-platform scan rides the same between-polls minute: it
reads only saved observations (Kalshi scout snapshots, saved
Polymarket books, and -- at most once an hour through its own
paced, pause-keeping fetch -- the public PredictIt snapshot),
runs complete_set.cross_platform_scan, and writes what it found
to phase2_cross_scans. Equivalent-and-clearing pairs come back
as 'trade' findings on the record; nothing is executed across
platforms from here, because no cross-platform paper execution
path with both legs atomic exists yet -- a finding is a watch
with a number, never a half-placed pair. PredictIt findings are
watch-only by construction (its fee is unverified).

Everything here is local reads except that one hourly public
fetch, which keeps its own persisted pause: a 429 pauses that
host only, 5 -> 15 -> 30 -> 60 minutes, and no request is made
while paused.
"""
import json
import time
import urllib.error

from . import complete_set, maker

SCHEMA = """
CREATE TABLE IF NOT EXISTS maker_quotes(
 id INTEGER PRIMARY KEY, ts REAL, platform TEXT, market_key TEXT,
 outcome TEXT, token_id TEXT, fair_value REAL, bid REAL, ask REAL,
 bid_size REAL, ask_size REAL, filled_bid REAL DEFAULT 0,
 filled_ask REAL DEFAULT 0, checked_ts REAL, book_ts REAL,
 seconds_left REAL, life_seconds REAL, pulled INTEGER DEFAULT 0,
 reasons_json TEXT, state TEXT DEFAULT 'open');
CREATE INDEX IF NOT EXISTS maker_quotes_market
 ON maker_quotes(platform, market_key, ts);
CREATE TABLE IF NOT EXISTS maker_fills(
 id INTEGER PRIMARY KEY, quote_id INTEGER, ts REAL, side TEXT,
 contract TEXT, qty REAL, price REAL, basis TEXT, book_ts REAL);
CREATE TABLE IF NOT EXISTS maker_positions(
 id INTEGER PRIMARY KEY, platform TEXT, market_key TEXT,
 outcome TEXT, qty_yes REAL DEFAULT 0, qty_no REAL DEFAULT 0,
 cost REAL DEFAULT 0, state TEXT DEFAULT 'open', opened_ts REAL,
 updated_ts REAL, settled_ts REAL, result TEXT, pnl REAL,
 grade TEXT, reason TEXT,
 UNIQUE(platform, market_key, outcome, state));
CREATE TABLE IF NOT EXISTS phase2_cross_scans(
 id INTEGER PRIMARY KEY, ts REAL, kind TEXT, reason TEXT,
 markets TEXT, legs_json TEXT, expected_net REAL);
CREATE INDEX IF NOT EXISTS phase2_cross_ts
 ON phase2_cross_scans(ts);
"""

QUOTE_CAP = 100.0          # contracts of inventory room per market
QUOTE_BASE_SIZE = 10
MAX_BOOK_AGE_SECONDS = 900.0
PREDICTIT_COOLDOWNS = (300, 900, 1800, 3600)


def ensure_schema(farm):
    with farm.lock:
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def _table(farm, name):
    return farm.one("SELECT name FROM sqlite_master WHERE "
                    "type='table' AND name=?", (name,)) is not None


# -- books from the saved record ------------------------------------------

def _kalshi_yes_book(row):
    """A kalshi_orderbooks row -> the Yes book {bids, asks}.

    The row saves both sides' bids; the Yes asks are the No
    bids' complements (trading.book_asks), never invented."""
    from .trading import book_asks
    try:
        yes = json.loads(row.get("yes_bids_json") or "[]")
        no = json.loads(row.get("no_bids_json") or "[]")
    except Exception:
        return None
    book = {"yes": yes, "no": no}
    return {"bids": yes, "asks": book_asks(book, "yes")}


def _poly_book(row):
    try:
        return {"bids": json.loads(row.get("bids_json") or "[]"),
                "asks": json.loads(row.get("asks_json") or "[]")}
    except Exception:
        return None


class MakerLane:
    """Quotes, fills and settlements from saved books only."""

    def __init__(self, farm):
        self.farm = farm
        ensure_schema(farm)

    # -- positions ---------------------------------------------------
    def _position(self, platform, market_key, outcome, now):
        row = self.farm.one(
            "SELECT * FROM maker_positions WHERE platform=? AND "
            "market_key=? AND outcome=? AND state='open'",
            (platform, market_key, outcome))
        if row:
            return row
        pid = self.farm.ex(
            "INSERT INTO maker_positions(platform,market_key,"
            "outcome,opened_ts,updated_ts,reason) VALUES(?,?,?,?,?,?)",
            (platform, market_key, outcome, now, now,
             "Opened by the first simulated fill on this market."))
        return self.farm.one(
            "SELECT * FROM maker_positions WHERE id=?", (pid,))

    def _apply_fills(self, quote, fills, book_ts, now):
        if not fills:
            return 0
        pos = self._position(quote["platform"], quote["market_key"],
                             quote["outcome"], now)
        all_fills = [{"side": f["side"], "qty": f["qty"],
                      "price": f["price"], "contract": "yes"}
                     for f in fills]
        # Rebuild from every fill on the position's quotes so the
        # position is the fills, not an increment that can drift.
        rows = self.farm.q(
            "SELECT f.side,f.qty,f.price FROM maker_fills f "
            "JOIN maker_quotes q ON q.id=f.quote_id WHERE "
            "q.platform=? AND q.market_key=? AND q.outcome=?",
            (quote["platform"], quote["market_key"],
             quote["outcome"]))
        prior = [{"side": r["side"], "qty": r["qty"],
                  "price": r["price"], "contract": "yes"}
                 for r in rows]
        net = maker.position_net(prior + all_fills)
        with self.farm.lock:
            for f in fills:
                self.farm.db.execute(
                    "INSERT INTO maker_fills(quote_id,ts,side,"
                    "contract,qty,price,basis,book_ts) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (quote["id"], now, f["side"], "yes", f["qty"],
                     f["price"], f["basis"], book_ts))
            self.farm.db.execute(
                "UPDATE maker_positions SET qty_yes=?,qty_no=?,"
                "cost=?,updated_ts=? WHERE id=?",
                (net["qty_yes"], net["qty_no"], net["cost"], now,
                 pos["id"]))
            self.farm.db.commit()
        return len(fills)

    def _check_fills(self, now):
        """Open quotes against later real books, once per book."""
        made = 0
        quotes = self.farm.q(
            "SELECT * FROM maker_quotes WHERE state='open' AND "
            "pulled=0")
        for q in quotes:
            since = q.get("checked_ts") or q["ts"]
            books = []
            if q["platform"] == "kalshi" and _table(
                    self.farm, "kalshi_orderbooks"):
                rows = self.farm.q(
                    "SELECT * FROM kalshi_orderbooks WHERE "
                    "ticker=? AND receipt_ts>? ORDER BY receipt_ts",
                    (q["market_key"], since))
                books = [(r["receipt_ts"], _kalshi_yes_book(r))
                         for r in rows]
            elif q["platform"] == "polymarket" and _table(
                    self.farm, "polymarket_orderbooks"):
                rows = self.farm.q(
                    "SELECT * FROM polymarket_orderbooks WHERE "
                    "market_id=? AND token_id=? AND ts>? "
                    "ORDER BY ts", (q["market_key"], q["token_id"],
                                    since))
                books = [(r["ts"], _poly_book(r)) for r in rows]
            books = [(ts, b) for ts, b in books if b]
            if not books:
                continue
            remaining = {
                "bid": q["bid"], "ask": q["ask"], "pulled": False,
                "bid_size": max(0.0, float(q["bid_size"] or 0)
                                - float(q["filled_bid"] or 0)),
                "ask_size": max(0.0, float(q["ask_size"] or 0)
                                - float(q["filled_ask"] or 0)),
                "ts": q["ts"]}
            fills = maker.fills_from_book_cross(
                remaining, [b for _ts, b in books])
            last_ts = books[-1][0]
            fb = sum(f["qty"] for f in fills if f["side"] == "bid")
            fa = sum(f["qty"] for f in fills if f["side"] == "ask")
            made += self._apply_fills(q, fills, last_ts, now)
            done = (float(q["filled_bid"] or 0) + fb
                    >= float(q["bid_size"] or 0)
                    and float(q["filled_ask"] or 0) + fa
                    >= float(q["ask_size"] or 0))
            self.farm.ex(
                "UPDATE maker_quotes SET filled_bid=filled_bid+?,"
                "filled_ask=filled_ask+?,checked_ts=?,state=? "
                "WHERE id=?",
                (fb, fa, last_ts, "filled" if done else "open",
                 q["id"]))
        return made

    # -- new quotes ----------------------------------------------------
    def _candidates(self, now):
        out = []
        if _table(self.farm, "kalshi_orderbooks") and _table(
                self.farm, "kalshi_windows"):
            rows = self.farm.q(
                "SELECT b.*,w.open_ts,w.close_ts FROM "
                "kalshi_orderbooks b JOIN kalshi_windows w "
                "ON w.ticker=b.ticker WHERE b.id=(SELECT MAX(id) "
                "FROM kalshi_orderbooks WHERE ticker=b.ticker) "
                "AND b.receipt_ts>=? AND w.close_ts>? "
                "ORDER BY b.receipt_ts DESC LIMIT 4",
                (now - MAX_BOOK_AGE_SECONDS, now))
            for r in rows:
                book = _kalshi_yes_book(r)
                if book:
                    out.append({
                        "platform": "kalshi",
                        "market_key": r["ticker"], "outcome": "Yes",
                        "token_id": None, "book": book,
                        "book_ts": r["receipt_ts"],
                        "seconds_left": r["close_ts"] - now,
                        "life_seconds": r["close_ts"] - r["open_ts"]
                        if r.get("open_ts") else None})
        if _table(self.farm, "polymarket_orderbooks") and _table(
                self.farm, "polymarket_markets"):
            rows = self.farm.q(
                "SELECT b.*,m.end_ts,m.first_seen,m.outcomes_json "
                "FROM polymarket_orderbooks b JOIN "
                "polymarket_markets m ON m.market_id=b.market_id "
                "WHERE b.id=(SELECT MAX(id) FROM "
                "polymarket_orderbooks WHERE market_id=b.market_id "
                "AND token_id=b.token_id) AND b.ts>=? "
                "AND (m.closed=0 OR m.closed IS NULL) "
                "AND m.end_ts>? ORDER BY b.ts DESC LIMIT 8",
                (now - MAX_BOOK_AGE_SECONDS, now))
            seen = set()
            for r in rows:
                if r["market_id"] in seen:
                    continue
                # Quotes live on the first outcome's book only.
                try:
                    outcomes = json.loads(r.get("outcomes_json")
                                          or "[]")
                except Exception:
                    outcomes = []
                if outcomes and r.get("outcome") != outcomes[0]:
                    continue
                seen.add(r["market_id"])
                book = _poly_book(r)
                if book:
                    life = (r["end_ts"] - r["first_seen"]) \
                        if r.get("first_seen") else None
                    out.append({
                        "platform": "polymarket",
                        "market_key": r["market_id"],
                        "outcome": r.get("outcome") or "Yes",
                        "token_id": r.get("token_id"), "book": book,
                        "book_ts": r["ts"],
                        "seconds_left": r["end_ts"] - now,
                        "life_seconds": life})
        return out

    def _quote_new(self, now):
        made = 0
        per_platform = {}
        for cand in self._candidates(now):
            if per_platform.get(cand["platform"], 0) >= 2:
                continue
            if self.farm.one(
                    "SELECT id FROM maker_quotes WHERE platform=? "
                    "AND market_key=? AND state='open'",
                    (cand["platform"], cand["market_key"])):
                continue
            per_platform[cand["platform"]] = \
                per_platform.get(cand["platform"], 0) + 1
            pos = self.farm.one(
                "SELECT * FROM maker_positions WHERE platform=? "
                "AND market_key=? AND outcome=? AND state='open'",
                (cand["platform"], cand["market_key"],
                 cand["outcome"]))
            inventory = float((pos or {}).get("qty_yes") or 0)
            fv = maker.fair_value(cand["book"], flow_ewma=0.0)
            quote = maker.as_quotes(
                fv, inventory, QUOTE_CAP, cand["seconds_left"],
                cand["life_seconds"], base_size=QUOTE_BASE_SIZE)
            reasons = list(quote.get("reasons") or [])
            reasons.append("flow nudge 0: no saved signed-flow "
                           "series, so fair value is the "
                           "microprice alone")
            self.farm.ex(
                "INSERT INTO maker_quotes(ts,platform,market_key,"
                "outcome,token_id,fair_value,bid,ask,bid_size,"
                "ask_size,checked_ts,book_ts,seconds_left,"
                "life_seconds,pulled,reasons_json,state) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, cand["platform"], cand["market_key"],
                 cand["outcome"], cand["token_id"], fv,
                 quote.get("bid"), quote.get("ask"),
                 quote.get("bid_size"), quote.get("ask_size"),
                 cand["book_ts"], cand["book_ts"],
                 cand["seconds_left"], cand["life_seconds"],
                 1 if quote.get("pulled") else 0,
                 json.dumps(reasons),
                 "pulled" if quote.get("pulled") else "open"))
            made += 1
        return made

    # -- settlement ------------------------------------------------------
    def _result(self, pos):
        if pos["platform"] == "kalshi":
            for table in ("kalshi_windows", "scout_markets"):
                if _table(self.farm, table):
                    row = self.farm.one(
                        "SELECT result FROM %s WHERE ticker=? AND "
                        "result IN ('yes','no')" % table,
                        (pos["market_key"],))
                    if row:
                        return row["result"]
            return None
        market = self.farm.one(
            "SELECT closed FROM polymarket_markets WHERE "
            "market_id=?", (pos["market_key"],))
        snap = self.farm.one(
            "SELECT price_0 FROM polymarket_snapshots WHERE "
            "market_id=? ORDER BY id DESC LIMIT 1",
            (pos["market_key"],))
        if not market or not market["closed"] or not snap \
                or snap["price_0"] is None:
            return None
        if snap["price_0"] >= 0.99:
            return "yes"
        if snap["price_0"] <= 0.01:
            return "no"
        return None

    def _settle(self, now):
        done = []
        for pos in self.farm.q(
                "SELECT * FROM maker_positions WHERE state='open'"):
            result = self._result(pos)
            if result is None:
                continue
            pnl = maker.settle_value(
                {"qty_yes": pos["qty_yes"], "qty_no": pos["qty_no"],
                 "cost": pos["cost"]}, result)
            if pnl is None:
                continue
            grade = "win" if pnl > 0 else "loss" if pnl < 0 \
                else "flat"
            self.farm.ex(
                "UPDATE maker_positions SET state='settled',"
                "settled_ts=?,result=?,pnl=?,grade=?,reason=? "
                "WHERE id=?",
                (now, result, pnl, grade,
                 "Settled %s from the real recorded result: "
                 "simulation result $%+.4f (book-cross fills "
                 "only; not account money)." % (result, pnl),
                 pos["id"]))
            self.farm.ex(
                "UPDATE maker_quotes SET state='settled' WHERE "
                "platform=? AND market_key=? AND outcome=? AND "
                "state IN ('open','filled')",
                (pos["platform"], pos["market_key"], pos["outcome"]))
            done.append(pos["id"])
        return done

    # -- the cycle -------------------------------------------------------
    def cycle(self, now=None):
        now = time.time() if now is None else now
        settled = self._settle(now)
        fills = self._check_fills(now)
        stopped = False
        try:
            from .control import entries_held
            stopped = entries_held(self.farm) or bool(
                getattr(self.farm, "trading", None)
                and self.farm.trading.is_stopped())
        except Exception:
            stopped = False
        quoted = 0 if stopped else self._quote_new(now)
        out = {"lane": "maker", "ok": True, "settled": len(settled),
               "fills": fills, "quotes": quoted,
               "open_positions": len(self.farm.q(
                   "SELECT id FROM maker_positions "
                   "WHERE state='open'")),
               "text": "Maker simulation: %d new quotes, %d "
                       "simulated fills from later real books, "
                       "%d positions settled."
                       % (quoted, fills, len(settled))}
        trading = getattr(self.farm, "trading", None)
        if trading is not None and hasattr(trading, "heartbeat"):
            try:
                trading.heartbeat(
                    "maker", "ok", out["text"],
                    {"quotes": quoted, "fills": fills,
                     "settled": len(settled),
                     "open_positions": out["open_positions"]},
                    now=now, ok=True)
            except Exception:
                pass
        return out


# -- cross-platform observations and scan --------------------------------

def _kalshi_observations(farm, now):
    out = []
    if not (_table(farm, "scout_snapshots")
            and _table(farm, "scout_markets")):
        return out
    rows = farm.q(
        "SELECT s.*,m.asset,m.target,m.close_ts,m.rules_primary "
        "FROM scout_snapshots s JOIN scout_markets m "
        "ON m.ticker=s.ticker WHERE s.id=(SELECT MAX(id) FROM "
        "scout_snapshots WHERE ticker=s.ticker) AND s.ts>=?",
        (now - 3600,))
    for r in rows:
        rules = str(r.get("rules_primary") or "")
        source = None
        if "BRTI" in rules or "CF Benchmarks" in rules:
            source = "CF Benchmarks BRTI"
        elif "Chainlink" in rules:
            source = "Chainlink"
        out.append({
            "platform": "kalshi", "market_key": r["ticker"],
            "asset": r.get("asset"), "threshold": r.get("target"),
            "settle_ts": r.get("close_ts"), "source_class": source,
            "question": r["ticker"],
            "yes_ask": r.get("yes_ask"), "no_ask": r.get("no_ask"),
            "yes_bid": r.get("yes_bid"), "no_bid": r.get("no_bid"),
            "yes_ask_qty": r.get("yes_ask_size"),
            "no_ask_qty": r.get("no_ask_size"),
            "fee_known": True, "ts": r["ts"]})
    return out


def _polymarket_observations(farm, now):
    out = []
    if not (_table(farm, "polymarket_markets")
            and _table(farm, "polymarket_orderbooks")):
        return out
    from .polymarket import parse_crypto_market
    rows = farm.q(
        "SELECT * FROM polymarket_markets WHERE (closed=0 OR "
        "closed IS NULL) AND end_ts>? ORDER BY last_seen DESC "
        "LIMIT 200", (now,))
    for m in rows:
        parsed = parse_crypto_market(m.get("question"))
        if not parsed:
            continue
        asset, _kind, strike = parsed
        try:
            tokens = json.loads(m.get("token_ids_json") or "[]")
        except Exception:
            tokens = []
        if len(tokens) < 2:
            continue
        books = []
        for token in tokens[:2]:
            row = farm.one(
                "SELECT * FROM polymarket_orderbooks WHERE "
                "market_id=? AND token_id=? AND ts>=? ORDER BY "
                "id DESC LIMIT 1", (m["market_id"], token,
                                    now - 3600))
            if not row:
                books = []
                break
            book = _poly_book(row)
            if not book or not book["asks"]:
                books = []
                break
            books.append(book["asks"][0])
        if not books:
            continue
        out.append({
            "platform": "polymarket", "market_key": m["market_id"],
            "asset": asset, "threshold": strike,
            "settle_ts": m.get("end_ts"), "source_class": None,
            "question": m.get("question"),
            "yes_ask": books[0][0], "no_ask": books[1][0],
            "yes_bid": None, "no_bid": None,
            "yes_ask_qty": books[0][1], "no_ask_qty": books[1][1],
            "fee_rate": m.get("fee_rate"),
            "fee_exponent": m.get("fee_exponent"),
            "fee_known": m.get("fee_rate") is not None,
            "ts": now})
    return out


def predictit_observations(farm, now, getter=None):
    """The hourly public snapshot, with its own persisted pause.

    Returns (observations, status_text). At most one request an
    hour; a 429 pauses this host only on the shared escalation
    (5 -> 15 -> 30 -> 60 minutes) and no request is made while
    paused. Any other failure is one try, no inline retry."""
    paused_until = float(farm.get_setting(
        "phase2_predictit_paused_until", "") or 0)
    if now < paused_until:
        return [], "PredictIt is in its timed pause after a 429; " \
                   "no request was made."
    last = float(farm.get_setting("phase2_predictit_last_fetch", "")
                 or 0)
    if now - last < 3600:
        return [], ""
    from . import predictit
    client = predictit.PredictItClient(getter=getter) \
        if getter is not None else predictit.PredictItClient()
    try:
        obs = client.fetch_observations(deadline_ts=now + 10)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            streak = int(farm.get_setting(
                "phase2_predictit_429_streak", "") or 0) + 1
            pause = PREDICTIT_COOLDOWNS[
                min(streak - 1, len(PREDICTIT_COOLDOWNS) - 1)]
            farm.set_setting("phase2_predictit_429_streak",
                             str(streak))
            farm.set_setting("phase2_predictit_paused_until",
                             repr(now + pause))
            return [], ("PredictIt answered 429; that host alone "
                        "is paused for %d minutes and will resume "
                        "on its own." % (pause // 60))
        return [], "PredictIt snapshot failed (HTTP %s); one try, " \
                   "no retry." % e.code
    except Exception as e:
        return [], "PredictIt snapshot failed (%s: %s); one try, " \
                   "no retry." % (type(e).__name__, e)
    farm.set_setting("phase2_predictit_last_fetch", repr(now))
    farm.set_setting("phase2_predictit_429_streak", "0")
    return obs, "PredictIt public snapshot read: %d contracts, " \
                "watch-only (fee unverified)." % len(obs)


def cross_scan_cycle(farm, now=None, extra_observations=()):
    """Scan saved observations across platforms; record findings.

    Findings are deduplicated against the last hour so a standing
    gap is one record an hour, not one a minute."""
    now = time.time() if now is None else now
    ensure_schema(farm)
    obs = _kalshi_observations(farm, now) \
        + _polymarket_observations(farm, now) \
        + list(extra_observations or ())
    results = complete_set.cross_platform_scan(obs)
    written = 0
    for r in results:
        dupe = farm.one(
            "SELECT id FROM phase2_cross_scans WHERE markets=? "
            "AND kind=? AND reason=? AND ts>=?",
            (r.get("markets"), r["kind"], r["reason"], now - 3600))
        if dupe:
            continue
        farm.ex(
            "INSERT INTO phase2_cross_scans(ts,kind,reason,"
            "markets,legs_json,expected_net) VALUES(?,?,?,?,?,?)",
            (now, r["kind"], r["reason"], r.get("markets"),
             json.dumps(r.get("legs") or []), r.get("expected_net")))
        written += 1
    trades = sum(1 for r in results if r["kind"] == "trade")
    return {"lane": "cross-platform", "ok": True,
            "observations": len(obs), "findings": len(results),
            "trades": trades, "written": written,
            "text": "Cross-platform scan: %d observations, %d "
                    "findings (%d equivalent pairs clearing both "
                    "fees -- recorded as findings, not executed: "
                    "no atomic cross-platform paper path exists "
                    "yet)." % (len(obs), len(results), trades)}
