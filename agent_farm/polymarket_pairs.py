"""Polymarket Yes+No two-leg paper execution. Fake money only.

The mirror of kalshi_pairs.py for one two-outcome market on the
other exchange: one recorded book per outcome, both legs or
neither, quantity whole pairs capped by the thinner side's real
depth and by the price-gap cash budget, each leg walked level by
level with THIS market's own saved fee schedule (never another
exchange's fee, never a guessed one -- a market whose schedule
cannot be priced is watch-only, see complete_set.py). A pair is
bought only when both asks + both fees + the slippage allowance
stay under the $1 a pair settles for, with the safety margin
still left over.

Money: the ONE fake allowance (money.py), recorded in
arb_trades/arb_legs exactly like the Kalshi pairs and the coin
price gaps, so the account counts it once and the Records Keeper
holds its record the same way. An open pair's full cost leaves
the working money until settlement; settlement pays exactly $1
a pair from the market's real closed result, grades the trade,
sweeps the typed vault share of a win, and writes the audit
record. One open pair per market, so the same shown depth is
never bought twice. No account, no key, no real order path
exists here.
"""
import json

from . import calculations as calc
from . import complete_set
from .control import entries_held
from .records import sync_arb_record

BOOK = "arbitrage-paper"
DIRECTION = "buy Yes + buy No (Polymarket, one market)"
FEE_VERSION = "polymarket-per-market-taker-2026-12-16"
MAX_BOOK_AGE_SECONDS = 600.0    # quote-age filter: older is stale


def _book_levels(row):
    """A saved polymarket_orderbooks row -> {bids, asks} lists."""
    if not row:
        return {"bids": [], "asks": []}
    try:
        bids = json.loads(row.get("bids_json") or "[]")
    except Exception:
        bids = []
    try:
        asks = json.loads(row.get("asks_json") or "[]")
    except Exception:
        asks = []
    return {"bids": bids, "asks": asks}


def execute(farm, market_row, yes_book_row, no_book_row, now):
    """Buy both paper legs from these recorded books, or neither.

    Returns (trade_or_None, plain_reason). ``market_row`` is the
    lane's parsed market (fee fields included); the book rows are
    saved polymarket_orderbooks rows, Yes outcome first."""
    spot = getattr(farm, "spot", None)
    if not all(callable(getattr(spot, n, None))
               for n in ("settings", "arbitrage_balance", "missing")):
        return None, "Price-gap money is not set up, so no legs placed."
    if spot.missing(arb=True):
        return None, "Price-gap money is not set up, so no legs placed."
    trading = getattr(farm, "trading", None)
    if entries_held(farm) or (trading is not None
                              and trading.is_stopped()):
        return None, "Entries held or Emergency Stop: no pair bought."
    if farm.get_setting("price_gaps_off") == "1":
        return None, "Price gaps are off: no pair bought."
    market_id = str((market_row or {}).get("market_id") or "")
    if not market_id:
        return None, "No market identified; no legs placed."
    for row in (yes_book_row, no_book_row):
        if not row or now - float(row.get("ts") or 0) \
                > MAX_BOOK_AGE_SECONDS:
            return None, ("A saved book for this market is missing "
                          "or older than %d seconds; stale quotes "
                          "are not traded." % MAX_BOOK_AGE_SECONDS)
    if farm.one("SELECT id FROM arb_trades WHERE book=? AND "
                "product=? AND state='OPEN'", (BOOK, market_id)):
        return None, "A Yes+No pair on this market is already open."
    conflict = farm.one(
        "SELECT p.id FROM dynamic_picks p JOIN polymarket_signals s "
        "ON s.id=p.external_id WHERE s.market_id=? AND "
        "p.lane='polymarket' AND p.state IN ('pending','open')",
        (market_id,)) if farm.one(
            "SELECT name FROM sqlite_master WHERE type='table' AND "
            "name='polymarket_signals'") else None
    if conflict:
        return None, "A directional trade already uses this market's depth."
    cfg = spot.settings()
    bal = spot.arbitrage_balance()
    budget = bal.get("cash_room")
    if budget is None:
        budget = bal["budget"] or 0.0
    from .learning import record_evidence
    learned = record_evidence(farm, {"lane": "price_gaps"}, now)
    budget = float(budget or 0) * learned["factor"]
    margin_pct = float(cfg.get("margin_pct") or 0) \
        + 100 * learned["extra_edge"]
    slip_pct = float(cfg.get("slippage_pct") or 0)
    plan, why = complete_set.polymarket_pair_plan(
        farm, market_row, _book_levels(yes_book_row),
        _book_levels(no_book_row), budget,
        margin_pct=margin_pct, slip_pct=slip_pct)
    if not plan:
        return None, why
    qty = plan["quantity"]
    share = plan["yes_cost"] / (plan["yes_cost"] + plan["no_cost"]) \
        if (plan["yes_cost"] + plan["no_cost"]) > 0 else 0.5
    legs = [("buy yes", plan["yes_vwap"], plan["yes_fee"],
             plan["yes_cost"] + plan["yes_fee"]
             + plan["slippage"] * share),
            ("buy no", plan["no_vwap"], plan["no_fee"],
             plan["no_cost"] + plan["no_fee"]
             + plan["slippage"] * (1 - share))]
    reason = ("Both fake legs together from recorded books: %d "
              "Yes + %d No for $%.4f all in (this market's own "
              "taker fees on both legs and slippage), settling "
              "at $%d. From the one fake allowance; that cash is "
              "tied up until settlement."
              % (qty, qty, plan["total"], qty))
    detail = {"yes_book_id": yes_book_row.get("id"),
              "no_book_id": no_book_row.get("id"),
              "yes_book_ts": yes_book_row.get("ts"),
              "no_book_ts": no_book_row.get("ts"),
              "yes_levels": plan["yes_levels"],
              "no_levels": plan["no_levels"],
              "fee_version": FEE_VERSION,
              "fee_rate": (market_row or {}).get("fee_rate"),
              "fee_exponent": (market_row or {}).get("fee_exponent"),
              "budget": budget, "expected_net": plan["net"],
              "learning_trail": learned.get("trail"),
              "own_settings": {"budget_after_learning": budget,
                               "margin_pct": margin_pct},
              "assumption": "both legs fill from the recorded "
                            "books in one transaction or neither; "
                            "slippage allowance charged, margin "
                            "is the gate"}
    key = "polymarket-pair|%s|%s|%s" % (
        market_id, yes_book_row.get("id"), no_book_row.get("id"))
    with farm.lock:
        db = farm.db
        if db.execute("SELECT id FROM arb_trades WHERE product=? "
                      "AND (state='OPEN' OR idempotency_key=?)",
                      (market_id, key)).fetchone():
            return None, "That pair is already on the record."
        try:
            cur = db.execute(
                "INSERT INTO arb_trades(ts,book,scan_id,product,"
                "direction,buy_venue,sell_venue,quantity,buy_vwap,"
                "sell_vwap,buy_fee,sell_fee,buy_cost,sell_proceeds,"
                "net,net_after_fees,slippage_allowance,safety_margin,"
                "vault_sweep,state,grade,reason,detail,"
                "idempotency_key) VALUES(%s)" % ",".join("?" * 24),
                (now, BOOK, None, market_id, DIRECTION, "Polymarket",
                 "Polymarket settlement", qty,
                 plan["yes_vwap"] + plan["no_vwap"], 1.0,
                 plan["yes_fee"], plan["no_fee"], plan["total"], None,
                 0.0, plan["net_after_fees"], plan["slippage"],
                 plan["margin"], 0.0, "OPEN", None, reason,
                 json.dumps(detail), key))
            trade_id = cur.lastrowid
            db.executemany(
                "INSERT INTO arb_legs(trade_id,ts,venue,side,product,"
                "price,quantity,fee,amount,fee_preset,reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [(trade_id, now, "Polymarket", side, market_id,
                  price, qty, fee, amount, FEE_VERSION,
                  "fake leg, recorded books, both or neither")
                 for side, price, fee, amount in legs])
            db.commit()
        except Exception:
            db.rollback()      # never one leg on its own
            raise
    with farm.lock:
        sync_arb_record(farm.db, trade_id, now)
        farm.db.commit()
    if trading is not None and hasattr(trading, "audit"):
        trading.audit("polymarket-pair-open", reason,
                      {"trade_id": trade_id, "market_id": market_id,
                       "quantity": qty, "total": plan["total"],
                       "expected_net": plan["net"]},
                      ts=now, book=BOOK)
    return dict(plan, id=trade_id, market_id=market_id), reason


def settle(farm, now):
    """Pay open pairs whose real market has closed and decided:
    $1 a pair, whichever side won. Runs even under Emergency
    Stop -- money already in is never abandoned. Returns settled
    trade ids."""
    if not farm.one("SELECT name FROM sqlite_master WHERE "
                    "type='table' AND name='arb_trades'"):
        return []
    done = []
    for t in farm.q("SELECT * FROM arb_trades WHERE book=? AND "
                    "state='OPEN' AND direction=?", (BOOK, DIRECTION)):
        market = farm.one(
            "SELECT closed FROM polymarket_markets WHERE "
            "market_id=?", (t["product"],))
        snap = farm.one(
            "SELECT price_0 FROM polymarket_snapshots WHERE "
            "market_id=? ORDER BY id DESC LIMIT 1", (t["product"],))
        if not market or not market["closed"] or not snap \
                or snap["price_0"] is None:
            continue
        if snap["price_0"] >= 0.99:
            result = "yes"
        elif snap["price_0"] <= 0.01:
            result = "no"
        else:
            continue    # closed but not decided: wait
        payout = float(t["quantity"])          # $1 a pair, exactly
        net = payout - float(t["buy_cost"])
        cfg = {}
        spot = getattr(farm, "spot", None)
        if callable(getattr(spot, "settings", None)):
            cfg = spot.settings()
        vault = (float(calc.profit_sweep(net, cfg["vault_pct"] / 100))
                 if cfg.get("vault_pct") is not None else 0.0)
        grade = "win" if net > 0 else "loss" if net < 0 else "flat"
        note = (" Settled %s: $%.2f paid ($1 a pair), %s $%.4f "
                "after both fees and slippage%s."
                % (result, payout, grade, net,
                   ", $%.4f swept to its vault" % vault if vault
                   else ""))
        with farm.lock:
            farm.db.execute(
                "UPDATE arb_trades SET state='COMPLETED',"
                "sell_proceeds=?,net=?,vault_sweep=?,grade=?,"
                "reason=reason||? WHERE id=? AND state='OPEN'",
                (payout, net, vault, grade, note, t["id"]))
            farm.db.commit()
        with farm.lock:
            sync_arb_record(farm.db, t["id"], now)
            farm.db.commit()
        trading = getattr(farm, "trading", None)
        if trading is not None and hasattr(trading, "audit"):
            trading.audit(
                "polymarket-pair-settled",
                "%s Yes+No pair%s" % (t["product"], note),
                {"trade_id": t["id"], "market_id": t["product"],
                 "result": result, "payout": payout, "net": net,
                 "vault_sweep": vault, "grade": grade},
                ts=now, book=BOOK)
        done.append(t["id"])
    return done
