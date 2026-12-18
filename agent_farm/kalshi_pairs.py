"""Kalshi Yes+No two-leg paper execution. Fake money only.

One recorded real book, both legs or neither: quantity is whole
pairs, capped by the thinner side's real depth and by the
price-gap book's cash budget, each leg walked level by level with
the exact published taker fee (trading.taker_fee) per level. A
pair is bought only when both asks + both fees + the slippage
allowance + the safety margin stay under the $1 a pair settles
for. Both legs are written in ONE database transaction from that
same recorded book, so a one-leg directional accident cannot
exist: any failure rolls the whole trade back.

Money: the ONE fake allowance (money.py), the same cash Kalshi,
coins and Polymarket spend, recorded in arb_trades/arb_legs like
the coin price gaps. A pair ties up that cash until settlement,
so nothing is counted or spent twice. An open pair's full cost leaves the working money (see
spot.arbitrage_balance) and its net stays 0 until the real market
settles; settlement pays exactly $1 a pair, grades the trade,
sweeps the typed vault share of a win, and writes the hash-chained
audit record the Records Keeper checks. One open pair per market,
so the same shown depth is never bought twice a minute later.
No account, no key, no real order path exists here.
"""
import json
import math

from . import calculations as calc
from .fees import KALSHI_FEE_VERSION
from .money import meaningful_minimum
from .control import entries_held
from .trading import book_asks, taker_fee

BOOK = "arbitrage-paper"
DIRECTION = "buy Yes + buy No (Kalshi, one book)"


def _walk(asks, qty):
    cost = fee = 0.0
    left = float(qty)
    levels = []
    for price, shown in asks:
        take = min(float(shown), left)
        if take <= 0:
            continue
        cost += take * price
        fee += taker_fee(take, price)
        levels.append([price, take])
        left -= take
        if left <= 1e-12:
            break
    return cost, fee, levels


def plan(book, budget, cfg):
    """The best whole-pair size that really clears everything, or
    None. Candidates are the level boundaries of either side and
    the most pairs the cash budget covers; every candidate is
    re-walked at its final size, never scaled from the top price."""
    yes, no = book_asks(book, "yes"), book_asks(book, "no")
    depth = int(math.floor(min(sum(q for _p, q in yes),
                               sum(q for _p, q in no)) + 1e-9))
    if depth < 1 or not budget or budget <= 0:
        return None
    slip_pct = float(cfg.get("slippage_pct") or 0.0) / 100
    margin_pct = float(cfg.get("margin_pct") or 0.0) / 100

    def at(qty):
        yc, yf, yl = _walk(yes, qty)
        nc, nf, nl = _walk(no, qty)
        costs = yc + nc
        slippage = slip_pct * costs
        margin = margin_pct * costs
        total = costs + yf + nf + slippage
        return {"quantity": qty, "yes_cost": yc, "no_cost": nc,
                "yes_fee": yf, "no_fee": nf, "yes_levels": yl,
                "no_levels": nl, "yes_vwap": yc / qty,
                "no_vwap": nc / qty, "slippage": slippage,
                "margin": margin, "total": total,
                "net_after_fees": qty - costs - yf - nf,
                "net": qty - total}
    lo, hi = 0, depth          # most whole pairs the cash covers
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if at(mid)["total"] <= budget + 1e-9:
            lo = mid
        else:
            hi = mid - 1
    if lo < 1:
        return None
    sizes = {lo}
    for asks in (yes, no):
        run = 0.0
        for _p, q in asks:
            run += float(q)
            if 1 <= int(run) < lo:
                sizes.add(int(run))
    best = max((at(q) for q in sizes), key=lambda r: r["net"])
    # Strict: asks + both fees + slippage + margin under $1 a pair.
    return best if best["net"] > best["margin"] + 1e-9 else None


def execute(hive, book, scan_id, now):
    """Buy both paper legs from this recorded book, or neither.
    Returns (trade_or_None, plain_reason)."""
    spot = getattr(hive.farm, "spot", None)
    if not all(callable(getattr(spot, n, None))
               for n in ("settings", "arbitrage_balance", "missing")):
        return None, "Price-gap money is not set up, so no legs placed."
    if spot.missing(arb=True):
        return None, "Price-gap money is not set up, so no legs placed."
    if entries_held(hive.farm) or hive.is_stopped():
        return None, "Entries held or Emergency Stop: no pair bought."
    ticker = book["ticker"]
    def conflict():
        return hive.farm.one(
            "SELECT id FROM dynamic_picks WHERE symbol=? AND lane IN "
            "('kalshi','shadow-kalshi') AND state IN ('pending','open')",
            (ticker,)) if hive._table_exists("dynamic_picks") else None
    if conflict():
        return None, "A directional trade already uses this market's depth."
    if hive.farm.one("SELECT id FROM arb_trades WHERE book=? AND "
                     "product=? AND state='OPEN'", (BOOK, ticker)):
        return None, "A Yes+No pair on this market is already open."
    cfg = spot.settings()
    bal = spot.arbitrage_balance()
    # A pair is all cash (no coin half), so it may use the free
    # room up to the shown per-trade cap -- not half a retired pot.
    budget = bal.get("cash_room")
    if budget is None:
        budget = bal["budget"] or 0.0
    from .learning import record_evidence
    learned = record_evidence(hive.farm, {"lane":"price_gaps"}, now)
    budget = float(budget or 0) * learned["factor"]
    cfg = dict(cfg, margin_pct=float(cfg.get("margin_pct") or 0) + 100*learned["extra_edge"])
    p = plan(book, budget, cfg)
    # No dollar floor: a $12 pair that clears both exact fees,
    # slippage and margin is mathematically profitable (ev.py).
    if not p:
        return None, ("Does not clear both fees, slippage and margin "
                      "at a whole-pair size the price-gap cash covers; "
                      "no trade forced.")
    qty = p["quantity"]
    # Slippage is charged into the fills, split by leg cost, so the
    # settled net is exactly payout less the two legs' dollars.
    share = p["yes_cost"] / (p["yes_cost"] + p["no_cost"])
    legs = [("buy yes", p["yes_vwap"], p["yes_fee"],
             p["yes_cost"] + p["yes_fee"] + p["slippage"] * share),
            ("buy no", p["no_vwap"], p["no_fee"],
             p["no_cost"] + p["no_fee"] + p["slippage"] * (1 - share))]
    reason = ("Both fake legs together from one recorded book: %d "
              "Yes + %d No for $%.4f all in (both exact taker fees "
              "and slippage), settling at $%d. From the one fake "
              "allowance; that cash is tied up until settlement."
              % (qty, qty, p["total"], qty))
    detail = {"orderbook_id": book.get("id"),
              "receipt_ts": book.get("receipt_ts"),
              "yes_levels": p["yes_levels"], "no_levels": p["no_levels"],
              "fee_version": KALSHI_FEE_VERSION,
              "budget": budget, "expected_net": p["net"],
              "learning_trail": learned.get("trail"),
              "own_settings": {"budget_after_learning": budget, "margin_pct": cfg.get("margin_pct")},
              "assumption": "both legs fill from the same recorded "
              "book in one transaction or neither; slippage "
              "allowance charged, margin is the gate"}
    key = "kalshi-pair|%s|%s" % (ticker, book.get("id")
                                 or book.get("receipt_ts"))
    with hive.farm.lock:
        db = hive.farm.db
        if db.execute("SELECT id FROM arb_trades WHERE product=? AND "
                      "(state='OPEN' OR idempotency_key=?)",
                      (ticker, key)).fetchone():
            return None, "That pair is already on the record."
        if entries_held(hive.farm) or conflict():
            return None, "Entries held or directional depth conflict."
        try:
            cur = db.execute(
                "INSERT INTO arb_trades(ts,book,scan_id,product,"
                "direction,buy_venue,sell_venue,quantity,buy_vwap,"
                "sell_vwap,buy_fee,sell_fee,buy_cost,sell_proceeds,"
                "net,net_after_fees,slippage_allowance,safety_margin,"
                "vault_sweep,state,grade,reason,detail,"
                "idempotency_key) VALUES(%s)" % ",".join("?" * 24),
                (now, BOOK, scan_id, ticker, DIRECTION, "Kalshi",
                 "Kalshi settlement", qty,
                 p["yes_vwap"] + p["no_vwap"], 1.0, p["yes_fee"],
                 p["no_fee"], p["total"], None, 0.0,
                 p["net_after_fees"], p["slippage"], p["margin"], 0.0,
                 "OPEN", None, reason, json.dumps(detail), key))
            trade_id = cur.lastrowid
            db.executemany(
                "INSERT INTO arb_legs(trade_id,ts,venue,side,product,"
                "price,quantity,fee,amount,fee_preset,reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [(trade_id, now, "Kalshi", side, ticker, price, qty,
                  fee, amount, KALSHI_FEE_VERSION,
                  "fake leg, same recorded book, both or neither")
                 for side, price, fee, amount in legs])
            db.commit()
        except Exception:
            db.rollback()      # never one leg on its own
            raise
    from .records import sync_arb_record
    with hive.farm.lock:
        sync_arb_record(hive.farm.db, trade_id, now); hive.farm.db.commit()
    hive.audit("kalshi-pair-open", reason,
               {"trade_id": trade_id, "ticker": ticker, "quantity": qty,
                "total": p["total"], "expected_net": p["net"]},
               ts=now, book=BOOK)
    return dict(p, id=trade_id, ticker=ticker), reason


def settle(hive, now):
    """Pay open pairs whose real market has settled: $1 a pair,
    whichever side won. Runs even under Emergency Stop -- money
    already in is never abandoned. Returns settled trade ids."""
    if not hive._table_exists("arb_trades"):
        return []
    done = []
    for t in hive.farm.q("SELECT * FROM arb_trades WHERE book=? AND "
                         "state='OPEN' AND direction=?",
                         (BOOK, DIRECTION)):
        row = None
        for table in ("kalshi_windows", "scout_markets"):
            if hive._table_exists(table):
                row = hive.farm.one(
                    "SELECT result FROM %s WHERE ticker=? AND result "
                    "IN ('yes','no')" % table, (t["product"],))
            if row:
                break
        if not row:
            continue
        payout = float(t["quantity"])          # $1 a pair, exactly
        net = payout - float(t["buy_cost"])
        cfg = {}
        spot = getattr(hive.farm, "spot", None)
        if callable(getattr(spot, "settings", None)):
            cfg = spot.settings()
        vault = (float(calc.profit_sweep(net, cfg["vault_pct"] / 100))
                 if cfg.get("vault_pct") is not None else 0.0)
        grade = "win" if net > 0 else "loss" if net < 0 else "flat"
        note = (" Settled %s: $%.2f paid ($1 a pair), %s $%.4f after "
                "both fees and slippage%s."
                % (row["result"], payout, grade, net,
                   ", $%.4f swept to its vault" % vault if vault else ""))
        with hive.farm.lock:
            hive.farm.db.execute(
                "UPDATE arb_trades SET state='COMPLETED',"
                "sell_proceeds=?,net=?,vault_sweep=?,grade=?,"
                "reason=reason||? WHERE id=? AND state='OPEN'",
                (payout, net, vault, grade, note, t["id"]))
            hive.farm.db.commit()
        from .records import sync_arb_record
        with hive.farm.lock:
            sync_arb_record(hive.farm.db, t["id"], now); hive.farm.db.commit()
        hive.audit("kalshi-pair-settled",
                   "%s Yes+No pair%s" % (t["product"], note),
                   {"trade_id": t["id"], "ticker": t["product"],
                    "result": row["result"], "payout": payout,
                    "net": net, "vault_sweep": vault, "grade": grade},
                   ts=now, book=BOOK)
        done.append(t["id"])
    return done
