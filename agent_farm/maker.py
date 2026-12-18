"""Paper market making on binary markets. Fake money only.

Quoting both sides of a $1 binary: post a bid and an ask around a
fair value, earn the spread, and manage the inventory the fills
leave behind. The quoting math is the standard inventory-aware
shape, kept deliberately plain:

* Fair value starts from the book's microprice -- the mid
  weighted by the OTHER side's shown size, so a heavy bid side
  pulls fair value up -- nudged by a signed recent-flow average.
* The reservation price leans AWAY from held inventory: long
  inventory lowers both quotes (keener to sell, slower to buy
  more), short inventory raises them.
* The spread widens when recent fills have been toxic (the price
  kept moving against us right after we filled -- informed flow
  is picking us off, so we charge it more or step aside).
* Quotes are pulled near the end of a market's life, when a fill
  is a coin flip against faster information.

Fill honesty is the point of the simulation half. A paper quote
fills ONLY against something real that happened after it was
posted: a real trade print at or through the quote price, or a
later real book whose opposite best actually crosses it with
shown depth. Every fill records its basis -- 'trade print' or
'book cross' -- so a fill never pretends to be more real than
it is. With neither prints nor later books there are no fills,
only quotes. Nothing here places, or could place, a real order.
"""
import math

# Flow nudges and fair value never leave the tradeable band.
MAX_FLOW_NUDGE = 0.02
FAIR_FLOOR, FAIR_CEIL = 0.01, 0.99
# Toxicity scale: an average post-fill markout of 5 cents against
# us is as toxic as it gets (see update_toxicity).
TOXICITY_SCALE = 0.05
TOXICITY_MAX_WIDEN = 0.03


def _levels(book, name):
    out = []
    for level in (book or {}).get(name) or []:
        try:
            price, qty = float(level[0]), float(level[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0.0 <= price <= 1.0 and qty > 0:
            out.append((price, qty))
    return out


def _best(book, name, want_max):
    levels = _levels(book, name)
    if not levels:
        return None
    return (max if want_max else min)(levels, key=lambda x: x[0])


def microprice(book):
    """Depth-weighted mid from the best bid and ask levels.

    (ask * bid_qty + bid * ask_qty) / (bid_qty + ask_qty): the
    side showing MORE size pulls the price toward the other
    side's quote, which is exactly the information the top of
    the book carries. None on an empty or one-sided book -- a
    fair value invented from one side would be a guess.
    """
    bid = _best(book, "bids", True)
    ask = _best(book, "asks", False)
    if bid is None or ask is None:
        return None
    (bid_price, bid_qty), (ask_price, ask_qty) = bid, ask
    total = bid_qty + ask_qty
    if total <= 0:
        return None
    return (ask_price * bid_qty + bid_price * ask_qty) / total


def fair_value(book, flow_ewma=0.0):
    """Microprice nudged by signed recent flow, or None.

    The nudge is clamped to +/-2 cents however strong the flow
    average claims to be -- flow is a hint, not a price -- and
    the result is clamped into (0.01, 0.99), the band a binary
    can actually trade in.
    """
    mp = microprice(book)
    if mp is None:
        return None
    nudge = max(-MAX_FLOW_NUDGE,
                min(MAX_FLOW_NUDGE, float(flow_ewma or 0.0)))
    return max(FAIR_FLOOR, min(FAIR_CEIL, mp + nudge))


def as_quotes(fv, inventory, cap, seconds_left, life_seconds,
              gamma=0.05, base_spread=0.02, toxicity=0.0,
              base_size=10):
    """Two-sided quotes around fair value, or pulled with reasons.

    Reservation price r = fv - gamma * q * fv * (1 - fv), where
    q is inventory SCALED BY THE CAP (q = inventory / cap,
    clamped to [-1, 1]) -- the choice made here, because gamma
    then means the same thing whatever the cap is: at the cap,
    the lean is gamma times the binary's own variance term
    fv*(1-fv), biggest at 50 cents and zero at the edges, which
    is where inventory risk actually lives.

    Half-spread is base_spread/2 plus toxicity widening
    (toxicity in [0, 1] adds up to 3 cents). Sizes: the side
    that ADDS to a held position tapers as |q| approaches the
    cap (base_size * (1 - |q|), rounded); the side that reduces
    it keeps full size, because getting out is never rationed.

    Pulled (no quotes at all) when: fair value is unknown; the
    market has under 2% of its life left; or a short market
    (15 minutes or less of life) is in its final 60 seconds --
    the stretch where a fill is mostly someone faster knowing
    how it ends. Reasons are returned in plain words either way.
    """
    reasons = []
    pulled = {"bid": None, "ask": None, "bid_size": 0, "ask_size": 0,
              "pulled": True, "reasons": reasons}
    if fv is None:
        reasons.append("no fair value: the book is empty or one-sided")
        return pulled
    if not life_seconds or life_seconds <= 0:
        reasons.append("the market's length is unknown")
        return pulled
    if seconds_left is None or seconds_left <= 0:
        reasons.append("the market's time is already up")
        return pulled
    if seconds_left / float(life_seconds) < 0.02:
        reasons.append("under 2% of the market's life is left; "
                       "quotes are pulled")
        return pulled
    if seconds_left <= 60 and life_seconds <= 900:
        reasons.append("final minute of a short market; quotes "
                       "are pulled")
        return pulled
    cap = float(cap or 0.0)
    if cap <= 0:
        reasons.append("no inventory room: the position cap is zero")
        return pulled
    q = max(-1.0, min(1.0, float(inventory or 0.0) / cap))
    r = float(fv) - float(gamma) * q * float(fv) * (1.0 - float(fv))
    tox = max(0.0, min(1.0, float(toxicity or 0.0)))
    half = float(base_spread) / 2.0 + tox * TOXICITY_MAX_WIDEN
    bid = max(FAIR_FLOOR, min(FAIR_CEIL, r - half))
    ask = max(FAIR_FLOOR, min(FAIR_CEIL, r + half))
    if ask <= bid:      # clamped into a corner: widen back out
        ask = min(FAIR_CEIL, bid + 0.01)
    taper = int(round(float(base_size) * (1.0 - abs(q))))
    full = int(base_size)
    if q > 0:           # long: buying more is the adding side
        bid_size, ask_size = taper, full
    elif q < 0:         # short: selling more is the adding side
        bid_size, ask_size = full, taper
    else:
        bid_size = ask_size = full
    if tox > 0:
        reasons.append("spread widened: recent fills moved "
                       "against us (toxicity %.2f)" % tox)
    if q:
        reasons.append("quotes lean %s: holding %g of a %g cap"
                       % ("down" if q > 0 else "up",
                          float(inventory or 0.0), cap))
    return {"bid": round(bid, 4), "ask": round(ask, 4),
            "bid_size": bid_size, "ask_size": ask_size,
            "pulled": False, "reasons": reasons,
            "reservation": round(r, 4)}


def update_toxicity(prev_ewma, markout, alpha=0.2):
    """Fold one post-fill markout into the toxicity score.

    A markout is how far the price moved AGAINST the maker
    shortly after a fill, in price units, signed positive when
    it hurt (we bought and the price fell, or sold and it rose).
    The running average is an EWMA with weight ``alpha`` on the
    newest markout; the returned toxicity is that average
    divided by 5 cents and clamped to [0, 1] -- an average
    5-cent adverse move is fully toxic, a favourable average is
    zero, never negative.
    """
    prev = float(prev_ewma or 0.0)
    ewma = (1.0 - float(alpha)) * prev + float(alpha) * float(markout or 0.0)
    return max(0.0, min(1.0, ewma / TOXICITY_SCALE))


# -- fill simulation -------------------------------------------------------

def fills_from_tape(quote, tape):
    """Fills a posted quote would have had against real prints.

    ``tape`` is real trade prints {ts, price, qty} from AFTER
    the quote was posted (prints stamped at or before the
    quote's own ts are ignored when both carry one). A maker BID
    fills when a print's price is at or below the bid -- a seller
    really crossed down to it -- for the smaller of the print's
    quantity and the size still unfilled; a maker ASK fills the
    same way against prints at or above it. The fill price is
    the maker's own quote price. Every fill is stamped
    basis='trade print': a real trade happened there.
    """
    fills = []
    if not quote or quote.get("pulled"):
        return fills
    bid_left = float(quote.get("bid_size") or 0)
    ask_left = float(quote.get("ask_size") or 0)
    bid, ask = quote.get("bid"), quote.get("ask")
    quote_ts = quote.get("ts")
    for print_ in tape or []:
        if not isinstance(print_, dict):
            continue
        if quote_ts is not None and print_.get("ts") is not None \
                and float(print_["ts"]) <= float(quote_ts):
            continue
        try:
            price, qty = float(print_["price"]), float(print_["qty"])
        except (TypeError, ValueError, KeyError):
            continue
        if qty <= 0:
            continue
        if bid is not None and bid_left > 0 and price <= bid:
            take = min(bid_left, qty)
            fills.append({"side": "bid", "qty": take,
                          "price": float(bid), "basis": "trade print"})
            bid_left -= take
            qty -= take
        if qty > 0 and ask is not None and ask_left > 0 \
                and price >= ask:
            take = min(ask_left, qty)
            fills.append({"side": "ask", "qty": take,
                          "price": float(ask), "basis": "trade print"})
            ask_left -= take
    return fills


def fills_from_book_cross(quote, later_books):
    """Fills from later real books whose opposite best crosses us.

    A maker BID fills when a later book's best ASK is at or below
    the bid, and only up to the depth actually shown at that
    crossing level (levels priced at or through the bid count);
    a smaller depth is a partial fill and later books are then
    checked for the rest. The mirror holds for a maker ASK
    against a later best bid. Every fill is stamped
    basis='book cross' -- weaker evidence than a print, and
    labelled so, because a crossed book shows someone WOULD
    trade there, not that a trade happened.
    """
    fills = []
    if not quote or quote.get("pulled"):
        return fills
    bid_left = float(quote.get("bid_size") or 0)
    ask_left = float(quote.get("ask_size") or 0)
    bid, ask = quote.get("bid"), quote.get("ask")
    for book in later_books or []:
        if bid is not None and bid_left > 0:
            best_ask = _best(book, "asks", False)
            if best_ask is not None and best_ask[0] <= bid:
                depth = sum(q for p, q in _levels(book, "asks")
                            if p <= bid)
                take = min(bid_left, depth)
                if take > 0:
                    fills.append({"side": "bid", "qty": take,
                                  "price": float(bid),
                                  "basis": "book cross"})
                    bid_left -= take
        if ask is not None and ask_left > 0:
            best_bid = _best(book, "bids", True)
            if best_bid is not None and best_bid[0] >= ask:
                depth = sum(q for p, q in _levels(book, "bids")
                            if p >= ask)
                take = min(ask_left, depth)
                if take > 0:
                    fills.append({"side": "ask", "qty": take,
                                  "price": float(ask),
                                  "basis": "book cross"})
                    ask_left -= take
    return fills


# -- position and settlement accounting ------------------------------------

def position_net(fills):
    """Net position and net cost from a list of fills.

    A fill names its contract ('yes' or 'no'; a plain maker fill
    on the Yes book defaults to 'yes') and its direction: a bid
    fill BUYS, an ask fill SELLS (explicit 'action'/'buy'/'sell'
    on the fill wins when present). Buys add quantity and cost;
    sells reduce quantity and return their proceeds against the
    cost, so a fully round-tripped position's cost is its locked
    result, negative when it made money.
    """
    qty_yes = qty_no = cost = 0.0
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        try:
            qty, price = float(fill["qty"]), float(fill["price"])
        except (TypeError, ValueError, KeyError):
            continue
        contract = str(fill.get("contract")
                       or fill.get("outcome") or "yes").lower()
        action = str(fill.get("action") or "").lower()
        if action not in ("buy", "sell"):
            side = str(fill.get("side") or "").lower()
            action = "sell" if side in ("ask", "sell") else "buy"
        signed = qty if action == "buy" else -qty
        if contract.startswith("n"):
            qty_no += signed
        else:
            qty_yes += signed
        cost += signed * price
    return {"qty_yes": round(qty_yes, 6), "qty_no": round(qty_no, 6),
            "cost": round(cost, 6)}


def settle_value(position, result):
    """Payout minus cost once the real result is known.

    A Yes contract pays $1 when the result is yes and $0 when it
    is no; a No contract is the mirror. Short quantities pay out
    negative, which is what a short owes. ``result`` is 'yes' or
    'no' (True/False also read as yes/no). Unknown results raise
    nothing and pay nothing -- the position's cost comes back
    negated only when a real result exists; callers must not
    settle on a guess, so an unknown result returns None.
    """
    if isinstance(result, bool):
        result = "yes" if result else "no"
    result = str(result or "").strip().lower()
    if result not in ("yes", "no"):
        return None
    pos = position or {}
    payout = (float(pos.get("qty_yes") or 0.0) * (1.0 if result == "yes"
                                                  else 0.0)
              + float(pos.get("qty_no") or 0.0) * (1.0 if result == "no"
                                                   else 0.0))
    return round(payout - float(pos.get("cost") or 0.0), 6)
