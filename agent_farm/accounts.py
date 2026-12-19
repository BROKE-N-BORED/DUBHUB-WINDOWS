"""The Accounts view: every account and wallet DUBHUB knows,
in one place, from the one money truth.

One paper account today (the ONE fake allowance every lane
spends), the per-lane records inside it, what each lane is
watching, and each lane's proof status -- the record that
decides whether a lane could ever be trusted with real money.
PredictIt appears as what it honestly is: an account Joshua
made ($0 in it, nothing connected) whose public prices DUBHUB
may watch for the cross-platform gap check.  Nothing real is
connected anywhere in this view: no keys, no deposits, no real
balances.  When a real account is ever connected -- only on
Joshua's separate order, lane by lane -- it joins this same
list with its own proof line.

Every number here is read from the record (money.unified_money
for the account, dynamic_picks / arb_trades for the lanes); a
lane with no record says so instead of showing a zero that
looks measured.
"""
import time

from . import money as money_mod

LANE_LABELS = (("kalshi", "Kalshi"),
               ("polymarket", "Polymarket"),
               ("coins", "Coins"),
               ("price_gaps", "Price gaps / complete sets"),
               ("maker", "Maker (simulation)"))


def _maker_record(farm):
    """The maker lane's simulation ledger, in the same shape as
    the money lanes so the screen reads uniformly. These are
    simulated book-cross fills, not account money -- the label
    on the screen says so, and unified_money never counts them."""
    if not _exists(farm, "maker_positions"):
        return None
    fin = farm.one(
        "SELECT COUNT(*) n, SUM(CASE WHEN grade='win' THEN 1 "
        "ELSE 0 END) w, SUM(CASE WHEN grade='loss' THEN 1 ELSE 0 "
        "END) l, COALESCE(SUM(pnl),0) net FROM maker_positions "
        "WHERE state='settled'") or {}
    open_ = farm.one(
        "SELECT COUNT(*) n, COALESCE(SUM(cost),0) dollars FROM "
        "maker_positions WHERE state='open'") or {}
    return {"finished": int(fin.get("n") or 0),
            "wins": int(fin.get("w") or 0),
            "losses": int(fin.get("l") or 0),
            "net": round(float(fin.get("net") or 0), 4),
            "fees": 0.0,
            "open": int(open_.get("n") or 0),
            "open_dollars": round(float(open_.get("dollars") or 0), 4)}


def _exists(farm, table):
    return farm.one("SELECT name FROM sqlite_master WHERE "
                    "type='table' AND name=?", (table,)) is not None


def _lane_picks(farm, lane):
    """Finished record and open positions for one dynamic-picks
    lane.  Kalshi's lane covers its registered shadow rule too --
    they are one platform with one record (the Trades screen
    splits them; the account does not)."""
    if not _exists(farm, "dynamic_picks"):
        return None
    lanes = ("kalshi", "shadow-kalshi") if lane == "kalshi" \
        else (lane,)
    marks = ",".join("?" * len(lanes))
    fin = farm.one(
        "SELECT COUNT(*) n, SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) w,"
        "SUM(CASE WHEN pnl<0 THEN 1 ELSE 0 END) l,"
        "COALESCE(SUM(pnl),0) net,"
        "COALESCE(SUM(fee),0)+COALESCE(SUM(exit_fee),0) fees "
        "FROM dynamic_picks WHERE lane IN (%s) AND pnl IS NOT NULL "
        "AND state IN ('settled','closed')" % marks, lanes) or {}
    open_ = farm.one(
        "SELECT COUNT(*) n, COALESCE(SUM(dollars),0) dollars "
        "FROM dynamic_picks WHERE lane IN (%s) AND state IN "
        "('pending','open')" % marks, lanes) or {}
    return {"finished": int(fin.get("n") or 0),
            "wins": int(fin.get("w") or 0),
            "losses": int(fin.get("l") or 0),
            "net": round(float(fin.get("net") or 0), 4),
            "fees": round(float(fin.get("fees") or 0), 4),
            "open": int(open_.get("n") or 0),
            "open_dollars": round(float(open_.get("dollars") or 0), 4)}


def _arb_record(farm):
    """Two-leg paper trades (coin price gaps, Kalshi pairs,
    complete sets) share the arb_trades record."""
    if not _exists(farm, "arb_trades"):
        return None
    fin = farm.one(
        "SELECT COUNT(*) n, SUM(CASE WHEN net>0 THEN 1 ELSE 0 END) w,"
        "SUM(CASE WHEN net<0 THEN 1 ELSE 0 END) l,"
        "COALESCE(SUM(net),0) net,"
        "COALESCE(SUM(buy_fee),0)+COALESCE(SUM(sell_fee),0) fees "
        "FROM arb_trades WHERE state='COMPLETED'") or {}
    open_ = farm.one(
        "SELECT COUNT(*) n, COALESCE(SUM(buy_cost),0) dollars "
        "FROM arb_trades WHERE state='OPEN'") or {}
    return {"finished": int(fin.get("n") or 0),
            "wins": int(fin.get("w") or 0),
            "losses": int(fin.get("l") or 0),
            "net": round(float(fin.get("net") or 0), 4),
            "fees": round(float(fin.get("fees") or 0), 4),
            "open": int(open_.get("n") or 0),
            "open_dollars": round(float(open_.get("dollars") or 0), 4)}


def _watched(farm, now):
    """How many markets each platform is actually watching --
    counted from the last hour of the real record, so the
    number is the record's, not a setting's."""
    hour = now - 3600
    out = {}
    if _exists(farm, "kalshi_snapshots"):
        row = farm.one("SELECT COUNT(DISTINCT ticker) c FROM "
                       "kalshi_snapshots WHERE ts>=?", (hour,))
        out["kalshi"] = int(row["c"] or 0) if row else 0
    if _exists(farm, "scout_series"):
        row = farm.one("SELECT COUNT(*) c FROM scout_series")
        out["kalshi_series"] = int(row["c"] or 0) if row else 0
    if _exists(farm, "polymarket_markets"):
        row = farm.one("SELECT COUNT(*) c FROM polymarket_markets "
                       "WHERE last_seen>=?", (hour,))
        out["polymarket"] = int(row["c"] or 0) if row else 0
    try:
        from .spot import COINS
        out["coins"] = len(COINS)
    except Exception:
        out["coins"] = 0
    return out


def _proof_lines(farm, now):
    """Each lane's real-money unlock condition, stated from its
    own record: proven means its chances beat the market price
    out-of-sample (or, for packets, its fit earned the right to
    steer).  Anything less is 'not proven', in plain words."""
    lines = {}
    try:
        from . import packets
        for lane in ("kalshi", "polymarket"):
            fit = packets.active_fit(farm, lane)
            if fit and fit.get("plain"):
                lines[lane] = fit["plain"]
    except Exception:
        pass
    try:
        from . import analytics
        model = analytics.latest_model(farm)
        if model and model.get("plain"):
            lines.setdefault("kalshi_model", model["plain"])
    except Exception:
        pass
    return lines


def _usd(value):
    return "$%.2f" % float(value or 0)


def _signed_usd(value):
    v = float(value or 0)
    if v > 0:
        return "+$%.2f" % v
    if v < 0:
        return "-$%.2f" % abs(v)
    return "$0.00"


def _record_line(rec):
    """One lane's finished record in plain words."""
    if rec is None:
        return "No record yet."
    parts = []
    if rec["finished"]:
        parts.append("%d finished: %d won, %d lost, net %s, "
                     "fees %s."
                     % (rec["finished"], rec["wins"],
                        rec["losses"], _signed_usd(rec["net"]),
                        _usd(rec["fees"])))
    else:
        parts.append("No finished trades yet.")
    if rec["open"]:
        parts.append("%d open, %s in."
                     % (rec["open"], _usd(rec["open_dollars"])))
    return " ".join(parts)


def opening_view(view):
    """The Accounts tab's text: accounts and their balances,
    nothing else (Joshua's rule, 2026-12-19: "The accounts tab
    is for accounts.").  Each line is an account's name, its
    total, and its money parts -- cash free, in trades, set
    aside.  Anything that is not an account or a balance stays
    off the tab: no explainer text, no finished-trade records
    or fees (that is the Trades tab's information), no
    started-with history, no PredictIt note, no proof fits,
    allocation or governor detail, no watched-market counts.
    Those records live on the screens whose job they are, and
    the data behind them is untouched."""
    paper = view.get("paper")
    if not paper:
        return {"summary": "No paper test has been started on "
                           "this machine yet, so there is no "
                           "account to show.",
                "blocks": []}
    summary = ("Paper account: %s total -- %s cash free, %s in "
               "trades, %s set aside."
               % (_usd(paper["worth"]), _usd(paper["cash"]),
                  _usd(paper["in_trades"]),
                  _usd(paper["set_aside"])))
    platforms = view.get("platforms")
    rows = None
    if platforms and platforms.get("migrated"):
        rows = platforms.get("rows")
    labels = {"kalshi": "Kalshi", "polymarket": "Polymarket",
              "coins": "Coins",
              "price_gaps": "Price gaps / complete sets"}
    blocks = []
    for key in ("kalshi", "polymarket", "coins", "price_gaps"):
        if rows and key in rows:
            d = rows[key]
            blocks.append("%s: %s total -- %s cash free, %s in "
                          "trades, %s set aside."
                          % (labels[key], _usd(d["worth"]),
                             _usd(d["cash"]), _usd(d["in_trades"]),
                             _usd(d["vault"])))
    return {"summary": summary, "blocks": blocks}


def accounts_view(farm, now=None):
    """Everything the Accounts screen shows, as data."""
    now = time.time() if now is None else now
    uni = money_mod.unified_money(farm.db, now)
    watched = _watched(farm, now)
    lanes = []
    for key, label in LANE_LABELS:
        if key == "price_gaps":
            rec = _arb_record(farm)
        elif key == "maker":
            rec = _maker_record(farm)
        else:
            rec = _lane_picks(farm, key)
        lanes.append({"lane": key, "label": label, "record": rec,
                      "watched": watched.get(key)})
    gov = {}
    try:
        from . import governor
        gov = governor.evaluate_all(farm, now)
        if isinstance(gov, list):
            gov = {g["lane"]: g for g in gov if g}
    except Exception:
        gov = {}
    # Per-platform paper accounts (v2.4.0): each platform's own
    # balance and set-aside, from money.platform_money -- the
    # same attribution the Home totals roll up.
    platforms = None
    try:
        pm = money_mod.platform_money(farm.db, now)
        if pm:
            platforms = {"migrated": pm["migrated"],
                         "rows": pm["platforms"],
                         "totals": pm["totals"]}
    except Exception:
        platforms = None
    alloc_lines = []
    try:
        from . import allocation
        alloc_lines = allocation.analyst_status(farm, now)
    except Exception:
        alloc_lines = []
    proof = _proof_lines(farm, now)
    view = {
        "now": now,
        "paper": ({"started": uni["started"], "cash": uni["cash"],
                   "in_trades": uni["in_trades"],
                   "set_aside": uni["vault"], "worth": uni["worth"],
                   "finished_net": uni["finished_result"],
                   "finished_count": uni["finished_count"],
                   "open_count": uni["open_count"],
                   "mismatch": uni["reconciliation_mismatch"]}
                  if uni else None),
        "platforms": platforms,
        "allocation_lines": alloc_lines,
        "lanes": lanes,
        "watched": watched,
        "governor": gov,
        "proof": proof,
        "external": [{
            "name": "PredictIt",
            "status": "Account made (Joshua's, $0 in it). Public "
                      "prices watched for the cross-platform gap "
                      "check; no money connected, no keys, nothing "
                      "deposited.",
            "balance": 0.0}],
        "plain": _plain(uni, lanes, watched, gov, farm,
                        platforms=platforms,
                        alloc_lines=alloc_lines)}
    view["opening"] = opening_view(view)
    return view


def _plain(uni, lanes, watched, gov, farm=None, platforms=None,
           alloc_lines=None):
    if not uni:
        return ["No paper test has been started on this machine "
                "yet, so there is no account to show."]
    lines = ["Paper account: $%.2f total -- $%.2f cash free, "
             "$%.2f in trades, $%.2f set aside. Started with "
             "$%.2f; finished trades net $%+.2f over %d trades."
             % (uni["worth"], uni["cash"], uni["in_trades"],
                uni["vault"], uni["started"],
                uni["finished_result"], uni["finished_count"])]
    if platforms and platforms.get("migrated"):
        labels = {"kalshi": "Kalshi", "polymarket": "Polymarket",
                  "coins": "Coins",
                  "price_gaps": "Price gaps / complete sets"}
        for key in ("kalshi", "polymarket", "coins",
                    "price_gaps"):
            d = platforms["rows"][key]
            lines.append(
                "%s account: $%.2f total -- $%.2f cash free, "
                "$%.2f in trades, $%.2f set aside (started "
                "with $%.2f of the pot; finished net $%+.2f "
                "over %d trades)."
                % (labels[key], d["worth"], d["cash"],
                   d["in_trades"], d["vault"], d["start"],
                   d["finished"], d["finished_count"]))
    for line in (alloc_lines or []):
        lines.append(line)
    for lane in lanes:
        rec = lane["record"]
        if rec is None:
            lines.append("%s: no record yet." % lane["label"])
        else:
            lines.append(
                "%s: %d finished (%d won, %d lost), net $%+.2f, "
                "fees $%.2f; %d open with $%.2f in."
                % (lane["label"], rec["finished"], rec["wins"],
                   rec["losses"], rec["net"], rec["fees"],
                   rec["open"], rec["open_dollars"]))
    lines.append("Watching now: Kalshi %d markets (%d series "
                 "scouted), Polymarket %d markets seen in the "
                 "last hour, %d coins."
                 % (watched.get("kalshi", 0),
                    watched.get("kalshi_series", 0),
                    watched.get("polymarket", 0),
                    watched.get("coins", 0)))
    for lane, g in (gov or {}).items():
        if g:
            lines.append("Governor, %s: %s" % (lane, g["plain"]))
    if farm is not None:
        try:
            from .architecture import architecture_status
            lines.extend(architecture_status(farm))
        except Exception:
            pass
    lines.append("PredictIt: account made, $0 in it, public "
                 "prices only -- nothing real connected anywhere.")
    lines.append("Real money stays locked until a lane's own "
                 "record proves it beats the market price "
                 "out-of-sample AND Joshua says go, lane by lane.")
    return lines
