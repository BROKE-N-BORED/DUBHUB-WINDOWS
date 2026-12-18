"""One fake-money allowance for every trading lane. Paper only.

2026-12-16 fix. The build you saw had a $1,000 main book, a
separate $1,000 coin book, $500 for price gaps and an older $100
manual book, overlapping so the headline could not be added up.
There is now ONE allowance (``dyn_allowance``, the amount chosen
once). Kalshi, coins, Polymarket, coin price gaps and the Kalshi
Yes+No pair all spend from the same cash; their records stay in
their own tables, and this module is the only place cash is
computed, so the same dollar cannot be spent twice across lanes.

The math, always:

    cash    = started + realized - vault - committed cost
    worth   = cash + waiting (reserved, $0 bought yet)
              + in_trades (actually bought, executable sell value)
              + vault

``waiting`` and ``in_trades`` are never merged on screen: money
reserved for a pick that has not bought anything is not "in a
trade". The reservation still comes out of cash, so the same
dollar cannot be spent twice while the pick waits. ``working``
stays as their sum for older callers. Fees count actual trades
only -- a refused or never-filled check paid no fee, whatever a
planning field on its row says.

The vault is part of worth, clearly: it is money set aside from
finished wins, never spent again, and never hidden outside the
total. ``realized`` is finished dynamic picks + finished
price-gap trades + finished coin campaigns that have no pick row
(mirrored campaigns are counted once, through their pick) + the
already-sold part of a part-sold open pick. The older manual
Kalshi book is retired: its rows stay on record, its cash is not
spendable and none of it is in this test's math.

No account, no key, no real order code.
"""
import json
import math
import sqlite3
import time

# Display compatibility only. This old 2% number is NOT a trade
# floor: venue minimums and positive expected value after exact
# fees live in ev.py, and no lane may gate or floor-up from here.
MEANINGFUL_FRACTION = 0.02
PRICE_STALE_SECONDS = {"kalshi": 180.0, "shadow-kalshi": 180.0,
                       "polymarket": 600.0, "coins": 900.0,
                       "shadow-coins": 900.0, "price_gaps": 180.0}
MIGRATION_KEY = "unified_money_migration"
# Legacy separate-cash settings retired by the migration. The
# values are kept inside the migration record, never as spendable
# money again.
LEGACY_CASH_KEYS = ("spot_paper_money", "spot_arb_money",
                    "spot_campaign_money", "trading_paper_money")


def meaningful_minimum(allowance):
    """Smallest real trade for this allowance, in dollars."""
    try:
        allowance = float(allowance or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(allowance * MEANINGFUL_FRACTION, 2) if allowance > 0 \
        else 0.0


def _tables(db):
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(db, tables, table, sql, args=()):
    if table not in tables:
        return []
    cur = db.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _setting(db, tables, key, default=""):
    rows = _rows(db, tables, "settings",
                 "SELECT value FROM settings WHERE key=?", (key,))
    return rows[0]["value"] if rows else default


def _num(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _json(text, fallback):
    try:
        out = json.loads(text or "")
    except Exception:
        return fallback
    return out if isinstance(out, type(fallback)) else fallback


def allowance_of(db):
    n = _num(_setting(db, _tables(db), "dyn_allowance"))
    return n if n and n > 0 else None


def migrate_unified_money(db, now=None):
    """Retire the separate books once, preserving every record.

    Runs only when the one allowance exists (a test that was
    started). Trade, campaign, scan and manual rows are never
    touched or deleted; only the separate-cash settings are
    cleared, after their old values and the row counts are saved
    in the migration record. Idempotent; the installer backup is
    handled outside this code. Returns the record, or None when
    no test was ever started.
    """
    now = time.time() if now is None else now
    tables = _tables(db)
    if "settings" not in tables:
        return None
    done = _setting(db, tables, MIGRATION_KEY)
    if done:
        return _json(done, {}) or None
    allowance = _num(_setting(db, tables, "dyn_allowance"))
    if not allowance or allowance <= 0:
        return None
    counts = {}
    for table in ("dynamic_picks", "spot_campaigns", "arb_trades",
                  "kalshi_paper", "kalshi_paper_orders"):
        rows = _rows(db, tables, table,
                     "SELECT COUNT(*) c FROM %s" % table)
        counts[table] = rows[0]["c"] if rows else 0
    record = {
        "ts": now, "allowance": allowance,
        "retired_cash_settings": {
            k: _setting(db, tables, k) for k in LEGACY_CASH_KEYS},
        "records_preserved": counts,
        "plain": ("One fake allowance of $%.2f now covers Kalshi, "
                  "coins, Polymarket and price gaps. The old "
                  "separate coin, price-gap and manual cash is "
                  "retired and not spendable; every trade and "
                  "record row was kept exactly as saved, and no "
                  "money was invented or removed from the test."
                  % allowance)}
    for key in LEGACY_CASH_KEYS:
        db.execute("INSERT INTO settings(key,value) VALUES(?,'') "
                   "ON CONFLICT(key) DO UPDATE SET value=''",
                   (key,))
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (MIGRATION_KEY, json.dumps(record, sort_keys=True)))
    db.commit()
    return record


def kalshi_taker_fee(contracts, price, multiplier=1.0):
    """Kalshi's published quadratic taker fee for one level.

    This is the same centicent-rounded formula trading.taker_fee
    exposes; it lives here too so the one money read never has to
    import a lane (and a lane can never invent a second mark).
    """
    contracts, price = _num(contracts), _num(price)
    if not contracts or contracts <= 0 or price is None \
            or not 0 < price < 1:
        return 0.0
    cost = contracts * price
    raw = multiplier * 0.07 * contracts * price * (1 - price)
    total = math.ceil((cost + raw) * 10000 - 1e-9) / 10000.0
    return round(total - cost, 6)


def polymarket_taker_fee(shares, price, rate, exponent=1.0):
    """Per-market Polymarket taker fee, or None when unknown."""
    shares, price, rate = _num(shares), _num(price), _num(rate)
    if shares is None or price is None or rate is None:
        return None
    if exponent is not None and _num(exponent) != 1.0:
        return None
    if not 0.0 <= price <= 1.0 or shares < 0 or rate < 0:
        return None
    fee = round(shares * rate * price * (1.0 - price), 5)
    return fee if fee >= 0.00001 else 0.0


def _levels(value):
    rows = _json(value, []) if isinstance(value, str) else (value or [])
    out = []
    for row in rows:
        try:
            price, qty = float(row[0]), float(row[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if math.isfinite(price) and math.isfinite(qty) \
                and price > 0 and qty > 0:
            out.append((price, qty))
    return sorted(out, reverse=True)


def executable_sell(levels, quantity, fee_fn, slippage_fraction=0.0):
    """Walk real bids for the whole remaining quantity.

    The unsellable remainder is worth $0 in the sell-now number,
    never the best bid and never the last level.  Exit fees are
    charged level by level; a declared slippage fraction moves
    each price before its fee.  ``fee_fn`` returning None makes
    the whole valuation honestly unknown.
    """
    quantity = max(0.0, float(quantity or 0.0))
    slip = max(0.0, min(0.95, float(slippage_fraction or 0.0)))
    left, gross, fees, slippage, walked = quantity, 0.0, 0.0, 0.0, []
    clean = _levels(levels)
    for price, shown in clean:
        if left <= 1e-12:
            break
        take = min(left, shown)
        effective = price * (1.0 - slip)
        fee = fee_fn(take, effective)
        if fee is None:
            return None
        gross += take * price
        slippage += take * (price - effective)
        fees += float(fee)
        walked.append([price, take, round(float(fee), 6)])
        left -= take
    sellable = quantity - left
    return {"value": round(gross - slippage - fees, 6),
            "gross": round(gross, 6), "exit_fees": round(fees, 6),
            "slippage": round(slippage, 6),
            "quantity": quantity, "sellable": round(sellable, 8),
            "unsellable": round(left, 8),
            "best_bid": clean[0][0] if clean else None,
            "levels": walked}


def _valuation(value, now, lane, state="executable", source="",
               price_ts=None, known=True, note="", close_ts=None,
               walk=None, sell_now=None):
    age = (max(0.0, float(now) - float(price_ts))
           if price_ts is not None else None)
    stale = bool(state == "executable" and age is not None
                 and age > PRICE_STALE_SECONDS.get(lane, 600.0))
    if stale:
        # The last depth-walked number may be carried so the
        # equation does not invent or erase money, but it is not
        # a known sell-now price and must never look live.
        state, known, sell_now = "stale", False, None
    out = {"value": round(float(value), 6), "state": state,
           "source": source, "price_ts": price_ts,
           "price_age_seconds": None if age is None else round(age, 1),
           "stale": stale, "known": bool(known),
           "executable": state == "executable" and bool(known),
           "note": note, "close_ts": close_ts,
           "sell_now": (round(float(value), 6)
                        if sell_now is None and state == "executable"
                        and known else sell_now),
           "quantity": None, "sellable": None, "unsellable": None,
           "exit_fees": None, "best_bid": None, "levels": []}
    if walk:
        out.update({k: walk.get(k) for k in (
            "quantity", "sellable", "unsellable", "exit_fees",
            "best_bid", "levels", "gross", "slippage")})
    if stale:
        out["note"] = ("Sell-now value is unknown because the saved "
                       "real buyers are old. The total carries the "
                       "last depth-walked value, not a live price. "
                       + note).strip()
    return out


def _unknown(cost, now, lane, note, close_ts=None, price_ts=None,
             source="no saved orderbook"):
    return _valuation(cost, now, lane, state="unknown", source=source,
                      price_ts=price_ts, known=False, note=note,
                      close_ts=close_ts, sell_now=None)


def _close_ts(db, tables, ticker):
    for table in ("kalshi_windows", "scout_markets"):
        rows = _rows(db, tables, table,
                     "SELECT close_ts FROM %s WHERE ticker=?" % table,
                     (ticker,))
        if rows and rows[0].get("close_ts") is not None:
            return float(rows[0]["close_ts"])
    return None


def pick_close_ts(db, row):
    """When this pick's market ends, from its own typed record.

    One place, so valuation, plan controls and the manual stop
    can never disagree about whether a market is already closed.
    Coins return the campaign time limit; None means not saved.
    """
    tables = _tables(db)
    lane = (row or {}).get("lane")
    if lane in ("kalshi", "shadow-kalshi"):
        return _close_ts(db, tables, row.get("symbol"))
    if lane == "polymarket":
        if row.get("external_kind") not in (None, "", "polymarket_signal"):
            return None
        rows = _rows(db, tables, "polymarket_signals",
                     "SELECT end_ts FROM polymarket_signals WHERE id=?",
                     (row.get("external_id"),)) \
            if row.get("external_id") is not None else []
        close = (rows[0].get("end_ts") if rows else None) \
            or _json(row.get("numbers"), {}).get("end_ts")
        return float(close) if close is not None else None
    if lane == "coins" and row.get("external_id") is not None:
        rows = _rows(db, tables, "spot_campaigns",
                     "SELECT ends FROM spot_campaigns WHERE id=?",
                     (row["external_id"],))
        close = rows[0].get("ends") if rows else None
        return float(close) if close is not None else None
    return None


def _kalshi_book(db, tables, ticker, now, close_ts=None):
    # A closed market is carried at its last book at or before the
    # close when one exists.  A later row can never dress itself
    # up as a live sell price.
    if close_ts is not None and now >= close_ts:
        rows = _rows(db, tables, "kalshi_orderbooks",
                     "SELECT * FROM kalshi_orderbooks WHERE ticker=? "
                     "AND receipt_ts<=? ORDER BY receipt_ts DESC LIMIT 1",
                     (ticker, close_ts + 5.0))
        if rows:
            return rows[0]
    rows = _rows(db, tables, "kalshi_orderbooks",
                 "SELECT * FROM kalshi_orderbooks WHERE ticker=? "
                 "AND receipt_ts<=? ORDER BY receipt_ts DESC LIMIT 1",
                 (ticker, float(now) + 5.0))
    return rows[0] if rows else None


def _kalshi_valuation(db, tables, row, left, cost, now):
    lane = row.get("lane") or "kalshi"
    close = _close_ts(db, tables, row.get("symbol"))
    book = _kalshi_book(db, tables, row.get("symbol"), now, close)
    if not book:
        state = "closed_waiting" if close is not None and now >= close \
            else "unknown"
        out = _unknown(
            cost, now, lane,
            "Closed, waiting for the result; no orderbook was saved, "
            "so it is carried at money in, not a live sell value."
            if state == "closed_waiting" else
            "No Kalshi orderbook is saved for this trade, so sell-now "
            "value is unknown and it is carried at money in.",
            close_ts=close)
        out["state"] = state
        return out
    side = "no" if str(row.get("side") or "yes").lower() == "no" \
        else "yes"
    walk = executable_sell(book.get(side + "_bids_json"), left,
                           kalshi_taker_fee)
    ts = book.get("receipt_ts")
    if close is not None and now >= close:
        return _valuation(
            walk["value"], now, lane, state="closed_waiting",
            source="last Kalshi orderbook before close", price_ts=ts,
            known=True, close_ts=close, walk=walk, sell_now=None,
            note="Closed, waiting for the result. Carried at the "
                 "last depth-walked book before close; this is not "
                 "a live sell value.")
    note = "Depth-walked Kalshi bids, exact exit fees out."
    if walk["unsellable"] > 1e-9:
        note += (" Only %g of %g could sell now; the rest counts "
                 "$0 in sell-now value." % (walk["sellable"], left))
    return _valuation(walk["value"], now, lane,
                      source="Kalshi orderbook", price_ts=ts,
                      known=True, note=note, close_ts=close, walk=walk)


def _polymarket_valuation(db, tables, row, left, cost, now):
    signal = None
    if row.get("external_kind") not in (None, "", "polymarket_signal"):
        return _unknown(cost, now, "polymarket",
                        "This trade record points at the wrong kind "
                        "of saved record, so no price is guessed.")
    if row.get("external_id") is not None:
        rows = _rows(db, tables, "polymarket_signals",
                     "SELECT * FROM polymarket_signals WHERE id=?",
                     (row["external_id"],))
        signal = rows[0] if rows else None
    numbers = _json(row.get("numbers"), {})
    close = (signal or {}).get("end_ts") or numbers.get("end_ts")
    close = float(close) if close is not None else None
    market = str((signal or {}).get("market_id") or row.get("symbol"))
    token = (signal or {}).get("token_id")
    if not token:
        state = "closed_waiting" if close is not None and now >= close \
            else "unknown"
        out = _unknown(
            cost, now, "polymarket",
            "The exact Polymarket side owned was not saved, so a "
            "look-alike Yes/No book is never used. Sell-now value "
            "is unknown and it is carried at money in.",
            close_ts=close)
        out["state"] = state
        return out
    books = _rows(db, tables, "polymarket_orderbooks",
                  "SELECT * FROM polymarket_orderbooks "
                  "WHERE market_id=? AND token_id=? AND ts<=? "
                  "ORDER BY ts DESC LIMIT 1",
                  (market, str(token), float(now) + 5.0))
    if not books:
        state = "closed_waiting" if close is not None and now >= close \
            else "unknown"
        out = _unknown(
            cost, now, "polymarket",
            "Closed, waiting for the result; no Polymarket book "
            "was saved, so it is carried at money in."
            if state == "closed_waiting" else
            "No Polymarket orderbook is saved for this outcome, so "
            "sell-now value is unknown and it is carried at money in.",
            close_ts=close)
        out["state"] = state
        return out
    book = books[0]
    rate = (signal or {}).get("fee_rate")
    exponent = (signal or {}).get("fee_exponent")
    if signal is None:
        rows = _rows(db, tables, "polymarket_markets",
                     "SELECT fee_rate,fee_exponent FROM "
                     "polymarket_markets WHERE market_id=?", (market,))
        if rows:
            rate, exponent = rows[0].get("fee_rate"), \
                rows[0].get("fee_exponent")
    walk = executable_sell(
        book.get("bids_json"), left,
        lambda q, p: polymarket_taker_fee(q, p, rate, exponent))
    ts = book.get("book_ts") or book.get("ts")
    if walk is None:
        return _unknown(cost, now, "polymarket",
                        "The Polymarket fee schedule for this market "
                        "is unknown, so no sell-now value is guessed.",
                        close_ts=close, price_ts=ts,
                        source="Polymarket orderbook")
    if close is not None and now >= close:
        return _valuation(
            walk["value"], now, "polymarket", state="closed_waiting",
            source="last Polymarket orderbook", price_ts=ts,
            known=True, close_ts=close, walk=walk, sell_now=None,
            note="Closed, waiting for the result. Carried at the "
                 "last depth-walked book; this is not a live sell "
                 "value.")
    note = "Depth-walked Polymarket bids, per-market exit fees out."
    if walk["unsellable"] > 1e-9:
        note += (" Only %g of %g could sell now; the rest counts "
                 "$0 in sell-now value." % (walk["sellable"], left))
    return _valuation(walk["value"], now, "polymarket",
                      source="Polymarket orderbook", price_ts=ts,
                      known=True, note=note, close_ts=close, walk=walk)


def _spot_book(db, tables, product, now, venue=None):
    if venue:
        rows = _rows(db, tables, "spot_orderbooks",
                     "SELECT * FROM spot_orderbooks WHERE product=? "
                     "AND venue=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                     (product, venue, float(now) + 5.0))
    else:
        rows = _rows(db, tables, "spot_orderbooks",
                     "SELECT * FROM spot_orderbooks WHERE product=? "
                     "AND ts<=? ORDER BY ts DESC LIMIT 1",
                     (product, float(now) + 5.0))
    return rows[0] if rows else None


def _coin_valuation(db, tables, product, quantity, held_cost, now,
                    fee_rate, slippage_fraction, lane="coins", venue=None):
    book = _spot_book(db, tables, product, now, venue)
    if not book:
        return _unknown(
            held_cost, now, lane,
            "No saved coin orderbook yet, so depth and sell-now "
            "value are unknown; held coins are carried at money in, "
            "never at a best-bid guess.")
    walk = executable_sell(
        book.get("bids_json"), quantity,
        lambda q, p: q * p * float(fee_rate or 0.0),
        slippage_fraction=slippage_fraction)
    note = ("Depth-walked %s bids, taker fee and %.2f%% slippage out."
            % (book.get("venue") or "coin",
               float(slippage_fraction or 0) * 100))
    if walk["unsellable"] > 1e-12:
        note += (" Only %.8g of %.8g could sell now; the rest "
                 "counts $0 in sell-now value."
                 % (walk["sellable"], quantity))
    return _valuation(walk["value"], now, lane,
                      source="%s orderbook" % (book.get("venue")
                                               or "Coin"),
                      price_ts=book.get("ts"), known=True, note=note,
                      walk=walk)


def _campaign_valuation(db, tables, c, now):
    lots = _json(c.get("lots"), [])
    params = _json(c.get("params"), {})
    cfg = params.get("cfg") or {}
    qty = sum(float(l.get("qty") or 0) for l in lots
              if isinstance(l, dict))
    held_cost = sum(float(l.get("cost") or 0) for l in lots
                    if isinstance(l, dict) and float(l.get("qty") or 0))
    cash = float(c.get("cash") or 0)
    vault = float(c.get("vault") or 0)
    if str(c.get("state") or "").upper() == "CLOSED":
        return _valuation(cash + vault, now, "coins", state="closed_waiting",
                          source="closed coin trade record",
                          price_ts=c.get("last_ts"), known=True,
                          sell_now=None,
                          note="Closed campaign cash and set-aside; "
                               "waiting only for its pick record to "
                               "catch up."), qty, held_cost or float(
                                   c.get("start_money") or 0)
    if not qty:
        return _valuation(cash + vault, now, "coins", state="waiting",
                          source="campaign record",
                          price_ts=c.get("last_ts"), known=True,
                          sell_now=None,
                          note="Nothing bought in this campaign yet."), \
            qty, held_cost
    held = _coin_valuation(
        db, tables, c.get("product"), qty, held_cost, now,
        params.get("fee") or 0.0,
        float(cfg.get("slippage_pct") or 0.0) / 100.0,
        venue="Coinbase")
    held = dict(held)
    held["held_value"] = held["value"]
    held["value"] = round(cash + vault + held["value"], 6)
    if held.get("sell_now") is not None:
        held["sell_now"] = round(cash + vault + held["sell_now"], 6)
    return held, qty, held_cost


def _shadow_coin_valuation(db, tables, row, left, cost, now):
    shadow = None
    if row.get("external_kind") not in (None, "", "shadow_pick"):
        return _unknown(cost, now, "shadow-coins",
                        "This trade record points at the wrong kind "
                        "of saved record, so no price is guessed.")
    if row.get("external_id") is not None:
        rows = _rows(db, tables, "shadow_picks",
                     "SELECT * FROM shadow_picks WHERE id=?",
                     (row["external_id"],))
        shadow = rows[0] if rows else None
    numbers = _json((shadow or {}).get("numbers"), {})
    product = str(row.get("symbol") or "")
    return _coin_valuation(
        db, tables, product, left, cost, now,
        numbers.get("taker_fee_fraction") or 0.0,
        numbers.get("taker_buffer_fraction") or 0.0,
        lane="shadow-coins", venue="Binance.US")


def _arb_valuation(db, tables, t, cost, now):
    direction = str(t.get("direction") or "")
    if "Yes+No" not in direction:
        return _unknown(cost, now, "price_gaps",
                        "This price-gap record is still open without "
                        "a saved executable book, so it is carried "
                        "at money in.")
    qty = float(t.get("quantity") or 0)
    close = _close_ts(db, tables, t.get("product"))
    if close is not None and now >= close:
        return _valuation(qty, now, "price_gaps",
                          state="closed_waiting",
                          source="Yes+No settlement terms",
                          price_ts=close, known=True, close_ts=close,
                          sell_now=None,
                          note="Closed, waiting for settlement. "
                               "The pair pays $1 a pair whichever "
                               "side won; this is not a live sell "
                               "value.")
    book = _kalshi_book(db, tables, t.get("product"), now, close)
    if not book:
        return _unknown(cost, now, "price_gaps",
                        "No Kalshi orderbook is saved for this pair, "
                        "so sell-now value is unknown and it is "
                        "carried at money in.", close_ts=close)
    yes = executable_sell(book.get("yes_bids_json"), qty,
                          kalshi_taker_fee)
    no = executable_sell(book.get("no_bids_json"), qty,
                         kalshi_taker_fee)
    walk = {"quantity": qty * 2,
            "sellable": yes["sellable"] + no["sellable"],
            "unsellable": yes["unsellable"] + no["unsellable"],
            "exit_fees": round(yes["exit_fees"] + no["exit_fees"], 6),
            "best_bid": None, "levels": [],
            "gross": round(yes["gross"] + no["gross"], 6),
            "slippage": 0.0}
    note = "Both legs depth-walked, exact Kalshi exit fees out."
    if walk["unsellable"] > 1e-9:
        note += " Unsellable contracts count $0 in sell-now value."
    return _valuation(yes["value"] + no["value"], now, "price_gaps",
                      source="Kalshi orderbook",
                      price_ts=book.get("receipt_ts"), known=True,
                      note=note, close_ts=close, walk=walk)


def _position(kind, row, cost, valuation, bought, waiting, **extra):
    value = float(valuation["value"])
    out = {"kind": kind, "row": row, "cost": round(float(cost), 6),
           "value": value, "bought": round(float(bought), 6),
           "waiting": round(float(waiting), 6),
           "in_value": round(value - float(waiting), 6),
           "known": valuation["known"],
           "price_ts": valuation.get("price_ts"),
           "valuation": valuation}
    # Flat copies are what screens/adapters read; they are the same
    # dict's facts, never a second calculation.
    for key in ("source", "price_age_seconds", "stale", "executable",
                "sell_now", "quantity", "sellable", "unsellable",
                "exit_fees", "best_bid", "close_ts"):
        out["price_source" if key == "source" else key] = \
            valuation.get(key)
    out["valuation_state"] = valuation.get("state")
    out["valuation_note"] = valuation.get("note") or ""
    out.update(extra)
    return out


def finished_trade_math(row):
    """One finished pick's real dollars, from its own saved row.

    Money in is what actually filled (contracts x average price +
    the entry fee), never the planned ``dollars`` when a fill is
    saved, and never scaled by what is left -- a finished trade has
    nothing left, which is exactly how it once showed $0 in. Coin
    campaigns save no fill price on the pick, so their money in is
    the campaign money the pick committed. Got back is the saved
    exit proceeds when there are any; a settled row that saved no
    proceeds (held to the end) gets money in + result, labelled
    derived so the screen can say so.
    """
    filled = float(row.get("filled") or 0)
    avg = row.get("avg_price")
    fee = float(row.get("fee") or 0)
    exit_fee = float(row.get("exit_fee") or 0)
    pnl = float(row.get("pnl") or 0)
    if filled and avg is not None:
        cost = filled * float(avg) + fee
    else:
        cost = float(row.get("dollars") or 0)
    proceeds = float(row.get("exit_proceeds") or 0)
    derived = not proceeds
    got_back = cost + pnl if derived else proceeds
    return {"cost": round(cost, 4), "fees": round(fee + exit_fee, 4),
            "entry_fee": round(fee, 4), "exit_fee": round(exit_fee, 4),
            "got_back": round(got_back, 4), "got_back_derived": derived,
            "pnl": round(pnl, 4)}


def vault_status(farm):
    """The set-aside facts, stated plainly and never credited to
    Joshua falsely: sweeps on/off, the percent, where the percent
    came from, and the dollars locked.  The percent's origin is
    tracked honestly in ``vault_pct_origin``: it reads "joshua"
    only after a set-percent command from Joshua runs; anything
    else (including no flag at all, as on installs from before
    the flag existed) is the assistant's untouched default.
    Locked history is neither released nor rewritten."""
    chosen = farm.get_setting("vault_pct_chosen", "") == "1"
    raw = _num(farm.get_setting("dyn_vault_pct", ""))
    origin = ("joshua" if farm.get_setting("vault_pct_origin", "")
              == "joshua" else "default")
    locked = 0.0
    try:
        m = unified_money(farm.db)
        locked = float((m or {}).get("vault") or 0.0)
    except Exception:
        pass
    if chosen and raw is not None:
        if origin == "joshua":
            plain = ("Set-aside sweeps are on: %.4g%% of each "
                     "win's profit. Joshua set that percent "
                     "himself; it changes whenever he says a new "
                     "number." % raw)
        else:
            plain = ("Set-aside sweeps are on: %.4g%% of each "
                     "win's profit. That percent was the "
                     "assistant's default, not picked by Joshua; "
                     "it changes whenever he says a number." % raw)
    else:
        plain = ("Set-aside sweeps are off. $%.2f already set "
                 "aside stays set aside." % locked)
    return {"chosen": chosen, "stored_pct": raw,
            "effective_pct": raw if chosen and raw is not None else 0.0,
            "locked_dollars": round(locked, 6),
            "sweeps_on": bool(chosen and raw),
            "pct_origin": origin, "plain": plain}


def chosen_vault_pct(farm):
    if farm.get_setting("vault_pct_chosen", "") != "1":
        return 0.0
    return _num(farm.get_setting("dyn_vault_pct", "")) or 0.0


def unified_money(db, now=None):
    """The one money truth, or None when no test was started.

    Direct indexed SQL only -- no lane objects, no scans -- so a
    populated database reads in well under a screen refresh.
    ``positions`` carries the internal open rows home_state turns
    into plain words; screens should read home_state, not this.
    """
    now = time.time() if now is None else now
    tables = _tables(db)
    allowance = _num(_setting(db, tables, "dyn_allowance"))
    if not allowance or allowance <= 0:
        return None
    picks = _rows(db, tables, "dynamic_picks",
                  "SELECT * FROM dynamic_picks WHERE state IN "
                  "('pending','open') ORDER BY id")
    agg = _rows(db, tables, "dynamic_picks",
                "SELECT state, COUNT(*) n, COALESCE(SUM(pnl),0) pnl, "
                "COALESCE(SUM(vault),0) vault, "
                "COALESCE(SUM(fee),0)+COALESCE(SUM(exit_fee),0) fees "
                "FROM dynamic_picks GROUP BY state")
    by_state = {r["state"]: r for r in agg}
    settled = by_state.get("settled") or {}
    campaigns = {c["id"]: c for c in _rows(
        db, tables, "spot_campaigns", "SELECT * FROM spot_campaigns")}
    mirrored = {r["external_id"] for r in _rows(
        db, tables, "dynamic_picks",
        "SELECT DISTINCT external_id FROM dynamic_picks "
        "WHERE lane='coins' AND external_id IS NOT NULL")}
    arb = _rows(db, tables, "arb_trades", "SELECT * FROM arb_trades")

    finished = float(settled.get("pnl") or 0)
    finished_count = int(settled.get("n") or 0)
    vault = float(settled.get("vault") or 0)
    # Actual trades only. Refused and never-filled rows can carry a
    # planned fee field; no money moved, so no fee was paid.
    fee_rows = _rows(
        db, tables, "dynamic_picks",
        "SELECT COALESCE(SUM(fee),0)+COALESCE(SUM(exit_fee),0) fees "
        "FROM dynamic_picks WHERE state IN ('settled','open') "
        "AND lane!='coins'")
    fees = float(fee_rows[0]["fees"] or 0) if fee_rows else 0.0
    # Campaign fees once, from the campaign itself.  A coin pick's
    # fee field is a copy that can lag later campaign fills.
    fees += sum(float(c.get("fees") or 0) for c in campaigns.values())
    lane_finished = {}
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT lane, COUNT(*) n, COALESCE(SUM(pnl),0) pnl "
                   "FROM dynamic_picks WHERE state='settled' "
                   "GROUP BY lane"):
        lane_finished[r["lane"]] = {"trades": r["n"],
                                    "result": round(r["pnl"], 4)}
    positions = []
    # Coin picks group by campaign: an add is a second pick row on
    # the same campaign, and the campaign is one trade, valued once.
    coin_groups, rest = {}, []
    for r in picks:
        if r["lane"] == "coins" and r.get("external_id") in campaigns:
            coin_groups.setdefault(r["external_id"], []).append(r)
        else:
            rest.append(r)
    partial = 0.0
    for r in rest:
        if r["state"] == "open" and r.get("filled"):
            filled = float(r["filled"])
            left = filled if r.get("remaining") is None \
                else float(r["remaining"])
            cost = (filled * float(r.get("avg_price") or 0)
                    + float(r.get("fee") or 0)) * left / filled
            partial += float(r.get("pnl") or 0)
            if r["lane"] in ("kalshi", "shadow-kalshi"):
                valuation = _kalshi_valuation(db, tables, r, left,
                                              cost, now)
            elif r["lane"] == "polymarket":
                valuation = _polymarket_valuation(db, tables, r, left,
                                                  cost, now)
            elif r["lane"] == "shadow-coins":
                valuation = _shadow_coin_valuation(db, tables, r, left,
                                                   cost, now)
            else:
                valuation = _unknown(
                    cost, now, r["lane"],
                    "No executable orderbook is saved for this lane, "
                    "so sell-now value is unknown and it is carried "
                    "at money in.")
            positions.append(_position("pick", r, cost, valuation,
                                       cost, 0.0))
        else:
            # Pending, or an open word with no fill/campaign: $0 is
            # bought.  Dollars stay reserved out of cash so they
            # cannot be spent twice, but they are waiting money.
            cost = float(r.get("dollars") or 0)
            valuation = _valuation(
                cost, now, r["lane"], state="waiting",
                source="trade record", price_ts=r.get("created"),
                known=True, sell_now=None,
                note="Waiting to buy; $0 bought yet.")
            positions.append(_position("pick", r, cost, valuation,
                                       0.0, cost))
    for cid, rows in coin_groups.items():
        c = campaigns[cid]
        cost = float(c.get("start_money") or 0) or sum(
            float(r.get("dollars") or 0) for r in rows)
        valuation, _qty, bought = _campaign_valuation(
            db, tables, c, now)
        unspent = float(c.get("cash") or 0) \
            if str(c.get("state") or "").upper() != "CLOSED" else 0.0
        positions.append(_position(
            "campaign", rows[0], cost, valuation, bought, unspent,
            rows=rows, campaign=c))
    for c in campaigns.values():
        if c["id"] in mirrored:
            continue
        if c.get("state") == "CLOSED":
            finished += (float(c.get("cash") or 0)
                         + float(c.get("vault") or 0)
                         - float(c.get("start_money") or 0))
            vault += float(c.get("vault") or 0)
            finished_count += 1
        else:
            valuation, _qty, bought = _campaign_valuation(
                db, tables, c, now)
            unspent = float(c.get("cash") or 0)
            positions.append(_position(
                "campaign", None, float(c.get("start_money") or 0),
                valuation, bought, unspent, rows=[], campaign=c))
    arb_finished = 0.0
    for t in arb:
        fees += float(t.get("buy_fee") or 0) + float(t.get("sell_fee") or 0)
        if t.get("state") == "OPEN":
            cost = float(t.get("buy_cost") or 0)
            positions.append(_position(
                "arb", t, cost, _arb_valuation(db, tables, t, cost, now),
                cost, 0.0))
        else:
            arb_finished += float(t.get("net") or 0)
            vault += float(t.get("vault_sweep") or 0)
    finished += arb_finished
    finished_count += sum(t.get("state") != "OPEN" for t in arb)
    if arb:
        lane_finished["price_gaps"] = {
            "trades": sum(t.get("state") != "OPEN" for t in arb),
            "result": round(arb_finished, 4)}
    committed = sum(p["cost"] for p in positions)
    working = sum(p["value"] for p in positions)
    waiting = sum(p.get("waiting") or 0 for p in positions)
    in_trades = sum(p.get("in_value") or 0 for p in positions)
    cash = allowance + finished + partial - vault - committed
    worth = cash + waiting + in_trades + vault
    unrealized = working - committed
    cross_check = allowance + finished + partial + unrealized
    mismatch = max(abs(worth - (cash + working + vault)),
                   abs(worth - cross_check))
    bought_positions = [p for p in positions
                        if float(p.get("bought") or 0) > 0]
    priced = [p for p in bought_positions
              if p.get("price_age_seconds") is not None
              and p.get("valuation_state") == "executable"]
    problems = []
    if mismatch > 0.01:
        problems.append("Money does not reconcile: the two worth "
                        "equations differ by $%.2f." % mismatch)
    original_started, money_added = _money_event_facts(
        db, tables, allowance)
    for p in bought_positions:
        if not p.get("known"):
            problems.append(p.get("valuation_note")
                            or "An open trade has no executable price.")
    return {
        "started": round(allowance, 2),
        "finished_result": round(finished, 4),
        "finished_count": finished_count,
        "partial_result": round(partial, 4),
        "vault": round(vault, 4),
        "committed": round(committed, 4),
        "working": round(working, 4),
        "waiting": round(waiting, 4),
        "in_trades": round(in_trades, 4),
        "waiting_count": sum(1 for p in positions
                             if (p.get("waiting") or 0) > 0
                             and not (p.get("bought") or 0)),
        "open_count": sum(1 for p in positions
                          if (p.get("bought") or 0) > 0),
        "bought": round(sum(p["bought"] for p in positions), 4),
        "unrealized": round(unrealized, 4),
        "open_result": round(unrealized, 4),
        "in_trades_result": round(unrealized, 4),
        "cash": round(cash, 4),
        "worth": round(worth, 4),
        "equation": {"cash": round(cash, 4),
                     "waiting": round(waiting, 4),
                     "in_trades": round(in_trades, 4),
                     "set_aside": round(vault, 4),
                     "worth": round(worth, 4)},
        "cross_check": {"started": round(allowance, 4),
                        "finished": round(finished, 4),
                        "partial": round(partial, 4),
                        "open_result": round(unrealized, 4),
                        "worth": round(cross_check, 4)},
        "reconciliation_mismatch": round(mismatch, 6),
        "reconciliation_problem": problems[0]
        if mismatch > 0.01 else "",
        "valuation_problems": problems,
        "valuation_complete": all(p.get("known")
                                  for p in bought_positions),
        "prices_stale": any(p.get("stale") for p in bought_positions),
        "price_age_seconds": max(
            (p["price_age_seconds"] for p in priced), default=None),
        "closed_waiting_count": sum(
            1 for p in positions
            if p.get("valuation_state") == "closed_waiting"),
        "fees": round(fees, 4),
        "meaningful_minimum": meaningful_minimum(allowance),
        "lane_finished": lane_finished,
        "counts_by_state": {k: v["n"] for k, v in by_state.items()},
        "original_started": original_started,
        "money_added": money_added,
        "positions": positions, "ts": now}


def _ensure_money_events(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS money_events("
        "id INTEGER PRIMARY KEY, ts REAL, kind TEXT, amount REAL, "
        "total_put_in REAL, note TEXT)")


def _money_event_facts(db, tables, allowance):
    rows = _rows(db, tables, "money_events",
                 "SELECT * FROM money_events ORDER BY id")
    if not rows:
        return round(float(allowance), 4), 0.0
    opening = next((r for r in rows if r.get("kind") == "opening"), None)
    original = float((opening or {}).get("amount") or allowance)
    added = sum(float(r.get("amount") or 0) for r in rows
                if r.get("kind") in ("deposit", "withdrawal"))
    return round(original, 4), round(added, 4)


def change_fake_amount(farm, amount, now=None):
    """Change total fake money put in as a recorded deposit or
    withdrawal, never by rewriting the test's history.

    Finished and open trades keep their dollars.  A withdrawal
    that would make free cash negative is refused whole.
    """
    now = time.time() if now is None else now
    amount = _num(amount)
    if not amount or not 0 < amount <= 1000000:
        return {"ok": False,
                "reason": "Nothing changed. The fake amount must be "
                          "above 0."}
    with farm.lock:
        current = unified_money(farm.db, now=now)
        if current is None:
            return {"ok": False,
                    "reason": "Nothing changed. Start the fake-money "
                              "test on Home first."}
        delta = round(float(amount) - float(current["started"]), 4)
        if not delta:
            return {"ok": True, "delta": 0.0,
                    "reason": "That is already the total fake money "
                              "put in. Nothing changed."}
        if float(current["cash"]) + delta < -0.005:
            return {"ok": False, "delta": delta,
                    "reason": ("Nothing changed. Taking out $%.2f "
                               "would leave free cash below $0 while "
                               "trades and set-aside money are still "
                               "in the test." % abs(delta))}
        _ensure_money_events(farm.db)
        if not farm.db.execute(
                "SELECT 1 FROM money_events LIMIT 1").fetchone():
            farm.db.execute(
                "INSERT INTO money_events(ts,kind,amount,total_put_in,"
                "note) VALUES(?,?,?,?,?)",
                (now, "opening", current["started"],
                 current["started"],
                 "Existing test opening amount, recorded before "
                 "its first amount change."))
        kind = "deposit" if delta > 0 else "withdrawal"
        farm.db.execute(
            "INSERT INTO money_events(ts,kind,amount,total_put_in,note) "
            "VALUES(?,?,?,?,?)",
            (now, kind, delta, amount,
             "Fake money %s by the owner; trade history unchanged."
             % ("added" if delta > 0 else "taken out")))
        farm.db.execute(
            "INSERT INTO settings(key,value) VALUES('dyn_allowance',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("%g" % amount,))
        farm.db.commit()
    return {"ok": True, "delta": delta, "kind": kind,
            "reason": ("$%.2f fake money %s and written down. Total "
                       "put in is now $%.2f; every trade stays as it "
                       "was." % (abs(delta),
                                 "added" if delta > 0 else "taken out",
                                 amount))}


def cash_available(db):
    """Spendable cash in the one allowance, or None if unstarted."""
    money = unified_money(db)
    return None if money is None else max(0.0, money["cash"])


def start_fake_money(farm, amount, start_watcher=True, now=None):
    """The one first-run click, backend only.

    The amount is the only choice. Nothing is saved or preselected
    before it; every number below is a code-set dynamic default
    (percentage limits that follow the amount, planned sells on,
    fees from each place's own schedule), not a form. Kalshi,
    coins, Polymarket, price gaps, records and the background
    watcher all turn on from this one allowance -- no separate
    coin or price-gap cash is created. An already-started test is
    never overwritten.
    """
    now = time.time() if now is None else now
    amount = _num(amount)
    if not amount or not 0 < amount <= 1000000:
        return {"ok": False, "reason": "Nothing started. The fake "
                "amount must be above 0."}
    picks = farm.trading.picks
    if picks.summary()["allowance"] is not None:
        return {"ok": False, "reason": "A fake-money test is "
                "already running; its money was not overwritten."}
    farm.set_setting("dyn_dynamic_bounds", "1")
    picks.save_settings({"allowance": "%g" % amount})
    picks.set_enabled(True)
    spot = farm.spot
    have = spot.settings()
    # Non-money lane defaults only. No paper_money, no arb_money,
    # no campaign_money: the allowance above is the only cash.
    spot.save_settings({k: v for k, v in {
        "goal_pct": 3, "drawdown_pct": 6, "days": 7,
        "fee_pct": 0.6, "slippage_pct": 0.1,
        "margin_pct": 0.2, "max_spacing_pct": 6}.items()
        if have.get(k) is None})
    if have.get("loss_policy") not in ("HOLD_FOR_PROFIT", "CUT_LOSSES"):
        # Planned sells must be able to sell: a trade that loses
        # enough gets out under its own plan, automatically.
        spot.pick_loss_policy("CUT_LOSSES")
    farm.set_setting("spot_continuous", "1")
    farm.set_setting("trading_recording", "1")
    farm.set_setting("polymarket_off", "0")
    farm.set_setting("entries_hold", "0")
    with farm.lock:
        _ensure_money_events(farm.db)
        farm.db.execute(
            "INSERT INTO money_events(ts,kind,amount,total_put_in,note) "
            "VALUES(?,?,?,?,?)",
            (now, "opening", amount, amount,
             "Fake-money test started."))
        farm.db.commit()
        record = migrate_unified_money(farm.db, now=now)
    watcher = None
    if start_watcher:
        try:
            from . import watcher as watcher_mod
            watcher = watcher_mod.set_watcher(farm, True)
        except Exception as e:
            watcher = {"ok": False, "text": str(e)}
    return {"ok": True, "amount": amount, "watcher": watcher,
            "migration": record,
            "reason": ("Started with $%.2f fake money. Kalshi, coins, "
                       "Polymarket and price gaps all work from that "
                       "one amount; planned sells are automatic."
                       % amount)}


def connect(source):
    """(db, close_it) for a Farm, a sqlite3 connection, or a path."""
    if isinstance(source, sqlite3.Connection):
        return source, False
    db = getattr(source, "db", None)
    if isinstance(db, sqlite3.Connection):
        return db, False
    conn = sqlite3.connect("file:%s?mode=ro" % source, uri=True)
    return conn, True
