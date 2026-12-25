"""Fake-money accounts for DUBHUB. Paper only.

History, honestly: until 2026-12-16 the build had separate
books per lane that could not be added up; the fix made ONE
allowance every lane spent from (that record is below, and the
unified totals it defined are still the totals). On 2026-12-18
Joshua ordered the money rebuilt to mirror real life: in real
life money lives PER PLATFORM (a Kalshi balance, a Polymarket
balance, coin-exchange balances), so paper now does too.
Kalshi, Polymarket and Coins each have their own paper account
-- their own starting share, their own cash, their own money in
trades and their own set-aside -- and the Home totals are the
rolled-up sum of the platform accounts. The price-gap /
complete-set record (arb_trades) keeps its own ledger as
before and is carried as its own bucket in the same breakdown;
the maker lane's simulation ledger is shown, flagged as
simulation, and never counted as account money.

The per-platform math is the unified math, attributed:

    cash_p  = start_p + finished_p + partial_p - vault_p
              - committed_p
    worth_p = cash_p + waiting_p + in_trades_p + vault_p

and the platform rows sum EXACTLY to the unified totals:
sum(start_p) is the one allowance, and every finished result,
vault sweep, open position and campaign is attributed to
exactly one platform (arb rows to the price_gaps bucket). The
split of the starting allowance across platforms is a recorded
migration (``migrate_platform_money``): each platform's share
of lifetime traded dollars, from the records themselves.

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
from pathlib import Path

# Display compatibility only. This old 2% number is NOT a trade
# floor: venue minimums and positive expected value after exact
# fees live in ev.py, and no lane may gate or floor-up from here.
MEANINGFUL_FRACTION = 0.02
PRICE_STALE_SECONDS = {"kalshi": 180.0, "shadow-kalshi": 180.0,
                       "polymarket": 600.0, "coins": 900.0,
                       "shadow-coins": 900.0, "price_gaps": 180.0}
MIGRATION_KEY = "unified_money_migration"
PLATFORM_MIGRATION_KEY = "platform_money_migration"
# The three platforms with their own paper accounts (v2.4.0,
# Joshua's order: paper mirrors real life, where money lives
# per platform). Lane -> platform attribution is the same map
# architecture.py uses; the price-gap / complete-set record
# rides as its own bucket, and the maker simulation is shown
# but never counted as account money.
PLATFORMS = ("kalshi", "polymarket", "coins")
PLATFORM_LANES = {"kalshi": ("kalshi", "shadow-kalshi"),
                  "polymarket": ("polymarket",),
                  "coins": ("coins", "shadow-coins")}
LANE_PLATFORM = {lane: p for p, lanes in PLATFORM_LANES.items()
                 for lane in lanes}
PLATFORM_BUCKETS = PLATFORMS + ("price_gaps",)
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


def vault_status(farm, platform=None):
    """The set-aside facts, stated plainly and never credited to
    Joshua falsely: sweeps on/off, the percent, where the percent
    came from, and the dollars locked.  The percent's origin is
    tracked honestly in ``vault_pct_origin``: it reads "joshua"
    for the percent Joshua set himself -- 75%, set on his Linux
    PC on 2026-12-18 and carried into every install of this one
    program (the Windows edition is the same program) at setup
    and on the upgrade path -- and anything else (including no
    flag at all, as on installs from before the flag existed)
    is the assistant's untouched default.  Locked history is
    neither released nor rewritten.

    With ``platform`` (v2.4.0), the same facts scoped to that
    platform's own account: its own percent when one was set for
    it, else the account-wide percent; its own locked dollars
    from platform_money."""
    if platform:
        pct = chosen_vault_pct(farm, platform)
        locked = 0.0
        try:
            pm = platform_money(farm.db)
            if pm:
                locked = float(pm["platforms"][platform]["vault"]
                               or 0.0)
        except Exception:
            pass
        origin = ("joshua" if farm.get_setting(
            "vault_pct_origin_%s" % platform, "") == "joshua"
            else "default")
        return {"chosen": pct > 0, "stored_pct": pct or None,
                "effective_pct": pct, "locked_dollars":
                round(locked, 6), "sweeps_on": pct > 0,
                "pct_origin": origin, "platform": platform,
                "plain": ("Set-aside sweeps for %s are %s: %.4g%% "
                          "of each win's profit goes to the %s "
                          "set-aside ($%.2f locked there)."
                          % (platform, "on" if pct > 0 else "off",
                             pct, platform, locked)) if pct > 0 else
                ("Set-aside sweeps for %s are off. $%.2f already "
                 "set aside there stays set aside."
                 % (platform, locked))}
    chosen = farm.get_setting("vault_pct_chosen", "") == "1"
    raw = _num(farm.get_setting("dyn_vault_pct", ""))
    raw_origin = farm.get_setting("vault_pct_origin", "")
    origin = raw_origin if raw_origin == "joshua" else "default"
    locked = 0.0
    try:
        m = unified_money(farm.db)
        locked = float((m or {}).get("vault") or 0.0)
    except Exception:
        pass
    off_by_choice = bool(chosen and raw is not None and raw == 0)
    if chosen and raw is not None and raw > 0:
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
    elif off_by_choice:
        plain = ("Set-aside sweeps are off: the set-aside "
                 "percent is set to 0, so no part of a win goes "
                 "to the set-aside. $%.2f already set aside "
                 "stays set aside." % locked)
    else:
        plain = ("Set-aside sweeps are off. $%.2f already set "
                 "aside stays set aside." % locked)
    return {"chosen": chosen, "stored_pct": raw,
            "effective_pct": raw if chosen and raw is not None else 0.0,
            "locked_dollars": round(locked, 6),
            "sweeps_on": bool(chosen and raw),
            "off_by_choice": off_by_choice,
            "pct_origin": origin, "plain": plain}


def chosen_vault_pct(farm, platform=None):
    """The set-aside percent in force. With ``platform``, that
    platform's own percent when one was chosen for it
    (``dyn_vault_pct_<platform>`` with its own chosen flag);
    otherwise the account-wide chosen percent -- so a percent
    Joshua set for the whole account (his 75%) governs every
    platform until a platform gets its own."""
    if platform:
        if farm.get_setting("vault_pct_chosen_%s" % platform,
                            "") == "1":
            return _num(farm.get_setting(
                "dyn_vault_pct_%s" % platform, "")) or 0.0
    if farm.get_setting("vault_pct_chosen", "") != "1":
        return 0.0
    return _num(farm.get_setting("dyn_vault_pct", "")) or 0.0


def choose_vault_pct(farm, pct, origin="joshua"):
    """Record a set-aside percent as a choice that was made.

    Writes the same three keys the coordinator set-aside
    commands write -- the percent, the chosen flag, and where
    the percent came from -- so a percent picked during account
    setup counts exactly like one given later.  0 is a real
    choice: sweeps off, on the record, never a silent absence.
    The default origin is "joshua": the percent in force is the
    one Joshua set (75%).
    """
    pct = _num(pct)
    if pct is None or not 0 <= pct <= 100:
        return {"ok": False,
                "reason": "Nothing changed. The set-aside percent "
                          "must be from 0 to 100."}
    farm.set_setting("dyn_vault_pct", "%g" % pct)
    farm.set_setting("vault_pct_chosen", "1")
    farm.set_setting("vault_pct_origin", origin or "joshua")
    return {"ok": True, "pct": pct,
            "reason": vault_status(farm)["plain"]}


# The set-aside percent in force, everywhere: the 75% Joshua
# set on his Linux PC on 2026-12-18. The Windows edition is an
# identical twin of the Linux edition -- same program, same
# settings -- so every install runs at 75% unless Joshua (or
# the person running that install) later gives a new number
# through the existing controls.
JOSHUA_VAULT_PCT = 75.0


def vault_setup_needed(farm):
    """True when a fake-money test is running but no set-aside
    percent has ever been chosen on this install.

    That state is the fresh-install defect: the sweep gate stays
    shut, wins sweep $0.00, and Home shows no set-aside at all.
    It is never a question for the user: ensure_vault_pct()
    closes it automatically with Joshua's 75%.

    Never-chosen means NOTHING is on record -- no percent, no
    origin. A percent on record with the chosen flag off is a
    pause (his 'pause set aside' clears the flag and keeps the
    percent), and the upgrade path must never silently undo
    his pause by re-applying 75% over it.
    """
    if farm.get_setting("vault_pct_chosen", "") == "1":
        return False
    if farm.get_setting("dyn_vault_pct", "") not in ("", None) \
            or farm.get_setting("vault_pct_origin", ""):
        return False
    try:
        return farm.trading.picks.summary()["allowance"] is not None
    except Exception:
        return False


def ensure_vault_pct(farm):
    """Apply Joshua's 75% to an install that never chose a
    percent (the upgrade path for installs started before the
    percent was part of setup, e.g. Fauve's laptop).

    Writes ONLY the three set-aside keys -- dyn_vault_pct=75,
    vault_pct_chosen=1, vault_pct_origin=joshua -- exactly the
    settings on Joshua's Linux PC. Amount, trades and every
    other record are untouched. Returns True when it applied
    the percent, False when a percent was already chosen or no
    account has been started.
    """
    if not vault_setup_needed(farm):
        return False
    result = choose_vault_pct(farm, JOSHUA_VAULT_PCT,
                              origin="joshua")
    return bool(result.get("ok"))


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
        # Per-platform accounts (v2.4.0): the same delta lands in
        # the platform starts, split by the allocation analyst's
        # current share weights (equal until it has evidence), so
        # the platform starts still sum to the total put in.
        starts = platform_starts(farm.db)
        if starts:
            try:
                from .allocation import share_weights
                weights = share_weights(farm)
            except Exception:
                weights = {}
            wsum = sum(float(weights.get(p, 0.0)) for p in PLATFORMS)
            if not wsum:
                weights = {p: 1.0 for p in PLATFORMS}
                wsum = float(len(PLATFORMS))
            assigned = 0.0
            ordered = sorted(
                PLATFORMS,
                key=lambda p: -float(weights.get(p, 0.0)))
            for p in ordered[:-1]:
                part = round(delta * float(weights.get(p, 0.0))
                             / wsum, 2)
                starts[p] = round(starts[p] + part, 2)
                assigned += part
            last = ordered[-1]
            starts[last] = round(starts[last]
                                 + round(delta - assigned, 2), 2)
            for p in PLATFORMS:
                farm.db.execute(
                    "UPDATE platform_accounts SET start=? "
                    "WHERE platform=?", (starts[p], p))
        farm.db.commit()
    return {"ok": True, "delta": delta, "kind": kind,
            "reason": ("$%.2f fake money %s and written down. Total "
                       "put in is now $%.2f; every trade stays as it "
                       "was." % (abs(delta),
                                 "added" if delta > 0 else "taken out",
                                 amount))}


def cash_available(db, platform=None):
    """Spendable cash in the one allowance, or None if
    unstarted. With ``platform``, that platform account's own
    free cash (v2.4.0 per-platform accounts)."""
    if platform:
        pm = platform_money(db)
        if pm is None:
            return None
        return max(0.0, pm["platforms"][platform]["cash"])
    money = unified_money(db)
    return None if money is None else max(0.0, money["cash"])


def start_fake_money(farm, amount, start_watcher=True, now=None,
                     vault_pct=None):
    """The one first-run click, backend only.

    The only choice is the amount. The set-aside percent is not
    asked: it is set automatically at setup to Joshua's 75% --
    the percent he set on his Linux PC on 2026-12-18, recorded
    with ``vault_pct_origin`` "joshua", exactly as on that PC --
    so sweeps are never silently absent on a started account.
    (A caller may still pass an explicit percent, which is then
    recorded the same way.) Every other number below is a
    code-set dynamic default (percentage limits that follow the
    amount, planned sells on, fees from each place's own
    schedule), not a form. Kalshi, coins, Polymarket, price gaps,
    records and the background watcher all turn on from this one
    allowance -- no separate coin or price-gap cash is created.
    An already-started test is never overwritten.
    """
    now = time.time() if now is None else now
    amount = _num(amount)
    if not amount or not 0 < amount <= 1000000:
        return {"ok": False, "reason": "Nothing started. The fake "
                "amount must be above 0."}
    if vault_pct is None:
        vault_pct = JOSHUA_VAULT_PCT
    vault_pct = _num(vault_pct)
    if vault_pct is None or not 0 <= vault_pct <= 100:
        return {"ok": False, "reason": "Nothing started. The "
                "set-aside percent must be from 0 to 100."}
    picks = farm.trading.picks
    if picks.summary()["allowance"] is not None:
        return {"ok": False, "reason": "A fake-money test is "
                "already running; its money was not overwritten."}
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
        # Per-platform accounts from the first click (v2.4.0):
        # no traded record exists yet, so the split is equal --
        # the allocation analyst's share weights take over from
        # evidence as it accumulates.
        platform_record = migrate_platform_money(farm.db, now=now)
    # The set-aside percent is part of starting the account:
    # Joshua's 75%, recorded with origin "joshua" exactly as on
    # his Linux PC, unless a caller passed an explicit percent.
    choose_vault_pct(farm, vault_pct, origin="joshua")
    # The book carries the version of the build that created it
    # (v2.4.15): a later build's first run reads that stamp and
    # starts a fresh book, per Joshua's rule that fresh builds
    # start fresh. A same-version restart matches the stamp and
    # never wipes.
    from .core import VERSION as _app_version
    farm.set_setting("book_version", _app_version)
    watcher = None
    if start_watcher:
        try:
            from . import watcher as watcher_mod
            watcher = watcher_mod.set_watcher(farm, True)
        except Exception as e:
            watcher = {"ok": False, "text": str(e)}
    reason = ("Started with $%.2f fake money. Kalshi, coins, "
              "Polymarket and price gaps all work from that "
              "one amount; planned sells are automatic."
              % amount)
    reason += (" Set-aside is set up: %g%% of each win's "
               "profit goes to the set-aside, where losses "
               "can't touch it." % vault_pct if vault_pct > 0
               else " The set-aside percent is set to 0, so "
               "sweeps are off.")
    return {"ok": True, "amount": amount, "watcher": watcher,
            "migration": record, "platform_migration":
            platform_record, "vault_pct": vault_pct,
            "reason": reason}


def platform_of_lane(lane):
    """The platform account a lane's money belongs to."""
    if lane in LANE_PLATFORM:
        return LANE_PLATFORM[lane]
    if lane in ("price_gaps", "gaps", "arb", "pairs"):
        return "price_gaps"
    return None


def _ensure_platform_accounts(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS platform_accounts("
        "platform TEXT PRIMARY KEY, start REAL, ts REAL)")


def platform_starts(db):
    """{platform: starting dollars} from the migration/start
    record, or None when no platform accounts exist yet."""
    tables = _tables(db)
    if "platform_accounts" not in tables:
        return None
    rows = _rows(db, tables, "platform_accounts",
                 "SELECT platform, start FROM platform_accounts")
    if not rows:
        return None
    return {r["platform"]: float(r["start"] or 0) for r in rows}


def _lifetime_traded_dollars(db, tables):
    """Each platform's lifetime traded dollars, from the
    records: every dynamic pick that ever carried money (filled
    cost when a fill is saved, else its committed dollars),
    attributed by lane. Coin campaigns are counted through
    their pick rows, never twice."""
    volumes = {p: 0.0 for p in PLATFORMS}
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT lane, filled, avg_price, fee, dollars "
                   "FROM dynamic_picks WHERE state NOT IN "
                   "('refused','no_fill')"):
        p = LANE_PLATFORM.get(r.get("lane"))
        if p is None:
            continue
        filled = float(r.get("filled") or 0)
        if filled and r.get("avg_price") is not None:
            volumes[p] += filled * float(r["avg_price"]) \
                + float(r.get("fee") or 0)
        else:
            volumes[p] += float(r.get("dollars") or 0)
    return volumes


def migrate_platform_money(db, now=None, weights=None):
    """Split the one allowance into per-platform starting
    balances, once, preserving every record.

    The split follows the records: each platform's share of
    lifetime traded dollars. A platform with no traded record
    cannot be attributed a share that way, so when any platform
    has zero lifetime volume, 10% of the allowance is first
    split equally among the zero-volume platforms and the rest
    follows volume; with no volume anywhere, the split is equal
    thirds (or the caller's weights, for a fresh start). Only
    the new platform_accounts rows and the migration record are
    written -- no trade, campaign or money row is touched, and
    the function proves before it writes that the platform
    accounts it is about to record sum back to the unified
    totals to the cent; if they do not, it writes nothing and
    returns {"ok": False, ...}.
    """
    now = time.time() if now is None else now
    tables = _tables(db)
    if "settings" not in tables:
        return None
    done = _setting(db, tables, PLATFORM_MIGRATION_KEY)
    if done:
        return _json(done, {}) or None
    allowance = _num(_setting(db, tables, "dyn_allowance"))
    if not allowance or allowance <= 0:
        return None
    before = unified_money(db, now)
    if before is None:
        return None
    volumes = _lifetime_traded_dollars(db, tables)
    total_volume = sum(volumes.values())
    if weights:
        wsum = sum(float(weights.get(p, 0.0)) for p in PLATFORMS)
        shares = {p: (float(weights.get(p, 0.0)) / wsum if wsum
                      else 1.0 / len(PLATFORMS)) for p in PLATFORMS}
        basis = "caller weights"
    elif total_volume > 0:
        zero = [p for p in PLATFORMS if volumes[p] <= 0]
        if zero:
            reserve = 0.10
            shares = {}
            for p in PLATFORMS:
                shares[p] = (reserve / len(zero) if p in zero else
                             (1.0 - reserve)
                             * volumes[p] / total_volume)
            basis = ("lifetime traded dollars; platforms with no "
                     "traded record split a 10% reserve equally")
        else:
            shares = {p: volumes[p] / total_volume
                      for p in PLATFORMS}
            basis = "lifetime traded dollars"
    else:
        shares = {p: 1.0 / len(PLATFORMS) for p in PLATFORMS}
        basis = "equal split (no traded record yet)"
    starts = {}
    assigned = 0.0
    ordered = sorted(PLATFORMS, key=lambda p: -shares[p])
    for p in ordered[:-1]:
        starts[p] = round(allowance * shares[p], 2)
        assigned += starts[p]
    starts[ordered[-1]] = round(allowance - assigned, 2)
    # Proof before writing: with these starts, the platform
    # accounts must reproduce the unified totals to the cent.
    _ensure_platform_accounts(db)
    for p in PLATFORMS:
        db.execute("INSERT INTO platform_accounts(platform,"
                   "start,ts) VALUES(?,?,?) ON CONFLICT(platform) "
                   "DO UPDATE SET start=excluded.start,"
                   "ts=excluded.ts", (p, starts[p], now))
    after_full = platform_money(db, now)
    after = (after_full or {}).get("totals")
    ok = bool(after) and abs(after["worth"] - before["worth"]) \
        <= 0.005 and abs(after["cash"] - before["cash"]) <= 0.005 \
        and abs(after["vault"] - before["vault"]) <= 0.005
    record = {"ok": ok, "ts": now, "allowance": allowance,
              "basis": basis,
              "volumes": {p: round(volumes[p], 2)
                          for p in PLATFORMS},
              "shares": {p: round(shares[p], 6) for p in PLATFORMS},
              "starts": starts,
              "worth_before": before["worth"],
              "worth_after": after["worth"] if after else None,
              "cash_before": before["cash"],
              "cash_after": after["cash"] if after else None,
              "vault_before": before["vault"],
              "vault_after": after["vault"] if after else None,
              "finished_count": before["finished_count"],
              "plain": ("The one allowance of $%.2f now stands as "
                        "per-platform starting balances (%s), "
                        "split by %s. Every trade, campaign and "
                        "record row was kept exactly as saved; "
                        "worth before $%.2f, worth after $%.2f."
                        % (allowance,
                           ", ".join("%s $%.2f" % (p, starts[p])
                                     for p in PLATFORMS),
                           basis, before["worth"],
                           after["worth"] if after else -1))}
    if not ok:
        db.rollback()
        return {"ok": False,
                "reason": "Platform split did not reconcile "
                          "(worth before $%.2f, after %s); nothing "
                          "was written." % (
                              before["worth"],
                              ("$%.2f" % after["worth"]) if after
                              else "unreadable"),
                "worth_before": before["worth"],
                "worth_after": after["worth"] if after else None}
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET "
               "value=excluded.value",
               (PLATFORM_MIGRATION_KEY,
                json.dumps(record, sort_keys=True)))
    db.commit()
    return record


def platform_money(db, now=None):
    """Per-platform paper accounts, or None when unstarted.

    Every figure is the unified money (unified_money) attributed
    to exactly one platform, so the platform rows sum to the
    unified totals to the cent; ``totals`` in the result IS the
    unified dict. Before the platform migration has run,
    ``migrated`` is False and every dollar stands under
    ``unattributed`` -- the totals still reconcile.
    """
    now = time.time() if now is None else now
    uni = unified_money(db, now)
    if uni is None:
        return None
    tables = _tables(db)
    starts = platform_starts(db) or {}
    migrated = bool(starts)
    out = {p: {"platform": p, "start": round(starts.get(p, 0.0), 4),
               "finished": 0.0, "partial": 0.0, "vault": 0.0,
               "committed": 0.0, "waiting": 0.0, "in_trades": 0.0,
               "finished_count": 0, "open_count": 0}
           for p in PLATFORM_BUCKETS}
    # Finished results, partial results and vault, per platform,
    # from the same rows unified_money totals.
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT lane, COALESCE(SUM(pnl),0) pnl, "
                   "COALESCE(SUM(vault),0) vault, COUNT(*) n "
                   "FROM dynamic_picks WHERE state='settled' "
                   "GROUP BY lane"):
        p = LANE_PLATFORM.get(r["lane"])
        if p:
            out[p]["finished"] += float(r["pnl"] or 0)
            out[p]["vault"] += float(r["vault"] or 0)
            out[p]["finished_count"] += int(r["n"] or 0)
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT lane, COALESCE(SUM(pnl),0) pnl "
                   "FROM dynamic_picks WHERE state='open' "
                   "AND filled IS NOT NULL AND filled>0 "
                   "GROUP BY lane"):
        p = LANE_PLATFORM.get(r["lane"])
        if p:
            out[p]["partial"] += float(r["pnl"] or 0)
    campaigns = {c["id"]: c for c in _rows(
        db, tables, "spot_campaigns", "SELECT * FROM spot_campaigns")}
    mirrored = {r["external_id"] for r in _rows(
        db, tables, "dynamic_picks",
        "SELECT DISTINCT external_id FROM dynamic_picks "
        "WHERE lane='coins' AND external_id IS NOT NULL")}
    for c in campaigns.values():
        if c["id"] in mirrored or c.get("state") != "CLOSED":
            continue
        out["coins"]["finished"] += (float(c.get("cash") or 0)
                                     + float(c.get("vault") or 0)
                                     - float(c.get("start_money")
                                             or 0))
        out["coins"]["vault"] += float(c.get("vault") or 0)
        out["coins"]["finished_count"] += 1
    for t in _rows(db, tables, "arb_trades", "SELECT * FROM arb_trades"):
        if t.get("state") != "OPEN":
            out["price_gaps"]["finished"] += float(t.get("net") or 0)
            out["price_gaps"]["finished_count"] += 1
        out["price_gaps"]["vault"] += float(t.get("vault_sweep")
                                             or 0)
    # Open money per platform, from unified_money's own valued
    # positions, so a platform's in-trades can never disagree
    # with the Home total.
    for pos in uni.get("positions") or []:
        if pos.get("kind") == "campaign":
            p = "coins"
        elif pos.get("kind") == "arb":
            p = "price_gaps"
        else:
            p = LANE_PLATFORM.get((pos.get("row") or {}).get("lane"))
        if p is None:
            continue
        out[p]["committed"] += float(pos.get("cost") or 0)
        out[p]["waiting"] += float(pos.get("waiting") or 0)
        out[p]["in_trades"] += float(pos.get("in_value") or 0)
        if float(pos.get("bought") or 0) > 0:
            out[p]["open_count"] += 1
    for p, d in out.items():
        d["cash"] = round(d["start"] + d["finished"] + d["partial"]
                          - d["vault"] - d["committed"], 4)
        d["worth"] = round(d["cash"] + d["waiting"]
                           + d["in_trades"] + d["vault"], 4)
        for k in ("finished", "partial", "vault", "committed",
                  "waiting", "in_trades"):
            d[k] = round(d[k], 4)
    totals = {k: round(sum(out[p][k] for p in PLATFORM_BUCKETS), 4)
              for k in ("start", "finished", "vault", "committed",
                        "waiting", "in_trades", "cash", "worth")}
    return {"platforms": out, "totals": totals,
            "migrated": migrated,
            "unified": {k: uni.get(k) for k in (
                "started", "cash", "worth", "vault", "in_trades",
                "waiting", "finished_result", "finished_count")},
            "ts": now}


def refusal_counts(db, now=None, window=86400.0):
    """Per-platform refusal counts by plain cause, from the
    records: the data path behind the Home/Work "why nothing
    happened" line. Causes are read off each refused pick's own
    saved reason, bucketed by the words the gates themselves
    wrote -- never re-judged here."""
    now = time.time() if now is None else now
    tables = _tables(db)
    out = {}
    causes = (("learned bound", ("learned", "allocation bound",
                                 "per-trade bound")),
              ("fee minimum", ("minimum viable", "fees stop",
                               "fee minimum", "under a cent")),
              ("governor protection", ("governor", "cooldown",
                                       "locked out", "taper",
                                       "paused")),
              ("book/depth", ("book", "depth", "liquidity",
                              "nobody was buying")),
              ("edge bar", ("edge", "bar", "deal")),
              ("no cash", ("cash", "room", "budget")))
    for r in _rows(db, tables, "dynamic_picks",
                   "SELECT lane, reason, terminal_reason FROM "
                   "dynamic_picks WHERE state='refused' "
                   "AND created>=?", (now - window,)):
        p = LANE_PLATFORM.get(r.get("lane")) or "other"
        text = ("%s %s" % (r.get("terminal_reason") or "",
                           r.get("reason") or "")).lower()
        cause = "other checks"
        for name, words in causes:
            if any(w in text for w in words):
                cause = name
                break
        slot = out.setdefault(p, {"total": 0, "by_cause": {}})
        slot["total"] += 1
        slot["by_cause"][cause] = slot["by_cause"].get(cause, 0) + 1
    return out


def connect(source):
    """(db, close_it) for a Farm, a sqlite3 connection, or a path."""
    if isinstance(source, sqlite3.Connection):
        return source, False
    db = getattr(source, "db", None)
    if isinstance(db, sqlite3.Connection):
        return db, False
    conn = sqlite3.connect(
        Path(str(source)).expanduser().resolve().as_uri()
        + "?mode=ro", uri=True)
    return conn, True
