"""Independent Risk and the shared risk allocator for the candidates in one cycle. Paper only.

Strategies emit intents; they do not size or approve themselves.
Risk recomputes, from settings, the registry and the books --
never from the strategy's own booleans -- the entries hold and
Emergency Stop, the control.py paper evidence verdict (proof
sizes and ranks paper; only benched/retired or a substantial
negative record refuses it), fees and break-even
(Kalshi's quadratic contract fee; the coins' dated venue preset,
venue-matched), data freshness, the typed caps, correlation-group
room, cash and vault where the books have them, and the loss
policy. Caps are your typed caps, or the labelled dynamic
test bounds when that test configuration is explicitly on
(picks.effective_limits -- percentages of allowance, not his
final numbers); a cap neither typed nor in those bounds refuses.

The allocator judges every lane's intents in ONE cycle, best
risk-adjusted expected $/day per dollar tied up first -- no fixed
pots, no first-come lane order, and no daily-loss stop (that
setting is never read). Held, stopped, benched/proven-negative, stale, no-edge,
wrong-fee or untyped-cap intents get $0, and so does dust under
the typed minimum allocation (the $0.50 dust floor the pick
chain already uses where none is typed). A $/day proof bar ranks
evidence; it never zeroes a paper trade that passed real gates.

A shadow pick is not capital. Shadow recording happens before
this module is asked anything and continues whatever it answers;
the intent, the risk verdict and the allocation are written down
so the $0 is visible instead of silent.

Honest limits: correlation groups are the underlying each intent
names (a BTC Kalshi window and a BTC coin share one group), not a
measured correlation matrix yet; cash/vault/reserved are read
from the dynamic book, with the spot book's vault and open count
reported beside them and never summed in twice; uncertainty is
the standard error of the expectancy at capacity where a record
states one; where none is stated the evidence factor prices
that ignorance instead of banning the paper trade; typed fee
overrides in a preset version are refused until Risk can recompute
them from the version alone.
"""
import json
import math
import time

from . import hive
from .control import entries_held, hold_reason, paper_capital_verdict
from .money import (meaningful_minimum, platform_money,
                    platform_of_lane, unified_money)
from .fees import KALSHI_FEE_VERSION, fee_fraction, get_preset
from .trading import taker_fee

# Typed in settings, or the explicit dynamic test bounds, or
# capital is refused. An untyped minimum allocation is the pick
# chain's existing $0.50 dust floor, never a choke cap.
DUST_DOLLARS = 0.50
CAP_SETTINGS = ("dyn_allowance", "risk_min_allocation_dollars")
COIN_LOSS_POLICIES = ("HOLD_FOR_PROFIT", "CUT_LOSSES")

INTENT_FIELDS = (
    "intent_key", "variant_id", "lane", "symbol", "side", "price",
    "fee_schedule_version", "capacity_dollars",
    "expectancy_dollars", "uncertainty_dollars", "holding_days",
    "data_ts", "max_data_age_seconds", "correlation_group",
    "max_loss_dollars", "loss_policy", "invalidation", "exit_plan",
    # "sizing": the sizing worker's verdict (sizing.py), carried
    # on the intent when the lane sized this pick through it.
    # An intent with a sizing dict is allocated by that verdict
    # (see plan_allocations); one without is allocated exactly
    # as before.
    "sizing")

SCHEMA = """
CREATE TABLE IF NOT EXISTS capital_intents(
 id INTEGER PRIMARY KEY, intent_key TEXT UNIQUE, cycle_key TEXT,
 ts REAL, variant_id TEXT, lane TEXT, symbol TEXT, side TEXT,
 price REAL, fee_schedule_version TEXT, capacity_dollars REAL,
 expectancy_dollars REAL, uncertainty_dollars REAL,
 holding_days REAL, data_ts REAL, correlation_group TEXT,
 intent TEXT);
CREATE TABLE IF NOT EXISTS risk_decisions(
 id INTEGER PRIMARY KEY, intent_id INTEGER, cycle_key TEXT,
 ts REAL, ok INTEGER, reasons TEXT, numbers TEXT,
 UNIQUE(intent_id, cycle_key));
CREATE TABLE IF NOT EXISTS capital_allocations(
 id INTEGER PRIMARY KEY, intent_id INTEGER, cycle_key TEXT,
 ts REAL, rank INTEGER, dollars REAL,
 expected_dollars_per_day REAL, score REAL, reason TEXT,
 numbers TEXT, UNIQUE(intent_id, cycle_key));
"""


def ensure_schema(farm):
    hive.ensure_schema(farm)
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('capital_intents','risk_decisions',"
            "'capital_allocations')").fetchone()[0]
        if have >= 3:
            return
        was = farm.db.in_transaction
        for statement in SCHEMA.split(";"):
            if statement.strip():
                farm.db.execute(statement)
        if not was:
            farm.db.commit()


def make_intent(**fields):
    """One strategy intent. Missing economics stay missing (None)
    and refuse capital later; they are never filled in here.

    expectancy_dollars is expected profit after all costs if the
    full capacity_dollars went in, over holding_days;
    uncertainty_dollars is that expectancy's standard error;
    claimed_fee_dollars is the fee already inside the expectancy,
    which Risk recomputes and compares.
    """
    intent = {name: fields.get(name) for name in INTENT_FIELDS}
    intent.update(fields)
    return intent


def _number(farm, key):
    try:
        value = float(farm.get_setting(key, "") or "")
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _table(farm, name):
    return bool(farm.one("SELECT name FROM sqlite_master WHERE "
                         "type='table' AND name=?", (name,)))


def portfolio_snapshot(farm):
    """Cash, vault and committed money from the ONE allowance
    (money.py): an open price-gap pair or campaign ties up the
    same cash a new intent would spend."""
    groups = {}
    if _table(farm, "dynamic_picks"):
        for r in farm.q("SELECT group_key, dollars FROM dynamic_picks "
                        "WHERE state IN ('pending','open')"):
            if r["group_key"]:
                groups[r["group_key"]] = round(
                    groups.get(r["group_key"], 0.0)
                    + (r["dollars"] or 0.0), 6)
    spot = {"open_campaigns": 0, "vault_dollars": 0.0}
    if _table(farm, "spot_campaigns"):
        rows = farm.q("SELECT state, vault FROM spot_campaigns")
        spot = {"open_campaigns":
                sum(r["state"] != "CLOSED" for r in rows),
                "vault_dollars": round(sum(r["vault"] or 0.0
                                           for r in rows), 6)}
    with farm.lock:
        m = unified_money(farm.db)
        # Per-platform cash, read the same way (money.platform_money
        # attributes the same unified figures to each platform):
        # a sized intent (sizing.py) is bound by ITS platform's
        # cash remaining, never the unified pool, so the context
        # carries each platform's cash beside the unified figure.
        pm = platform_money(farm.db) if m is not None else None
    platform_cash = {}
    if pm:
        platform_cash = {p: d.get("cash") for p, d in
                         (pm.get("platforms") or {}).items()}
    if m is None:
        return {"allowance": None, "realized": 0.0, "vault_dollars": 0.0,
                "reserved_dollars": 0.0, "group_reserved": groups,
                "spot_book": spot, "cash_dollars": None,
                "platform_cash": platform_cash}
    return {"allowance": m["started"], "realized": m["finished_result"],
            "vault_dollars": m["vault"],
            "reserved_dollars": m["committed"],
            "group_reserved": groups, "spot_book": spot,
            "cash_dollars": m["cash"], "worth_dollars": m["worth"],
            "platform_cash": platform_cash}


def _caps(farm):
    # Account facts only. No per-trade/exposure/correlation setting
    # governs a pick; capacity is that pick's own crew size.
    caps = {k: _number(farm, k) for k in CAP_SETTINGS}
    try:
        limits = farm.trading.picks.effective_limits() or {}
    except Exception:
        limits = {}
    if limits.get("allowance"): caps["dyn_allowance"] = float(limits["allowance"])
    caps["bounds_mode"] = "per_trade"
    caps["account_worth"] = limits.get("account_worth")
    if caps["risk_min_allocation_dollars"] is None:
        caps["risk_min_allocation_dollars"] = DUST_DOLLARS
    return caps

def risk_context(farm, intents, now=None):
    """Everything Risk reads, loaded in the main thread so the
    verdict itself is pure compute a worker can do."""
    ensure_schema(farm)
    now = time.time() if now is None else now
    proof, registry = {}, {}
    for intent in intents:
        key = (intent.get("variant_id"), intent.get("lane"))
        if key not in proof:
            ok, why, numbers = paper_capital_verdict(
                farm, key[0], key[1])
            proof["%s|%s" % key] = {"ok": ok, "reason": why,
                                    "numbers": numbers}
            row = farm.one("SELECT fee_schedule_version, status "
                           "FROM strategy_registry WHERE "
                           "variant_id=?", (str(key[0]),)) \
                if key[0] else None
            registry[str(key[0])] = row
    # Exact learning, loaded main-thread: bench/shrink/extra-edge
    # for this intent's exact band. Promote never qualifies.
    from .learning import adjustment_for, all_data_adjustment
    adjustments = {}
    for intent in intents:
        features = dict(intent)
        adj = adjustment_for(farm, intent.get("variant_id"), features)
        # All recorded data governs here too (2026-12-17): settled
        # windows picked or not, our finished trades at this price,
        # spread, movement and gaps raise the bar and cut size.
        try:
            wide = all_data_adjustment(farm, features, now)
        except Exception:
            wide = {"factor": 1.0, "extra_edge": 0.0, "notes": [],
                    "facts": {}, "sources": {}}
        # Exact-band and all-data evidence overlap (same markets):
        # apply the stronger single bounded adjustment, never sum
        # or multiply the same loss twice.
        from .learning import MAX_EXTRA_EDGE
        adj["extra_edge"] = round(min(MAX_EXTRA_EDGE, max(
            adj.get("extra_edge") or 0, wide["extra_edge"])), 6)
        adj["size_factor"] = round(min(
            adj.get("size_factor") if adj.get("size_factor")
            is not None else 1.0, wide["factor"]), 4)
        adj.setdefault("numbers", {}).update(
            all_data=wide["facts"], recorded_sources=wide["sources"],
            all_data_extra_edge=wide["extra_edge"],
            all_data_size_factor=wide["factor"])
        if wide["notes"]:
            adj["reason"] = ((adj.get("reason") or "") + " "
                             + "; ".join(wide["notes"]) + ".").strip()
        adjustments[str(intent.get("intent_key"))] = adj
    return {"now": now, "held": entries_held(farm),
            "hold_reason": hold_reason(farm) if entries_held(farm)
            else "",
            "stopped": farm.get_setting("farm_stopped") == "1"
            or farm.get_setting("trading_stopped") == "1",
            "caps": _caps(farm),
            "proof_bars": {lane: _number(
                farm, "proof_min_dollars_per_day_%s" % lane)
                for lane in {i.get("lane") for i in intents}},
            "spot_loss_policy":
                (farm.get_setting("spot_loss_policy", "") or "").strip(),
            "proof": proof, "registry": registry,
            "adjustments": adjustments,
            "portfolio": portfolio_snapshot(farm)}


def _fees(intent, reasons, numbers):
    """Recomputed fee at capacity and break-even, or a refusal."""
    price, capacity = intent.get("price"), intent.get("capacity_dollars")
    if not price or price <= 0 or not capacity or capacity <= 0:
        reasons.append("no real price or capacity to price fees on")
        return
    if intent.get("lane") == "kalshi":
        if intent.get("fee_schedule_version") != KALSHI_FEE_VERSION:
            reasons.append("fee schedule %r is not the Kalshi "
                           "quadratic schedule %s"
                           % (intent.get("fee_schedule_version"),
                              KALSHI_FEE_VERSION))
            return
        if not 0 < price < 1:
            reasons.append("Kalshi price %r is not a contract price"
                           % price)
            return
        contracts = intent.get("quantity")
        if not contracts or contracts < 1:
            contracts = int(capacity
                            / (price + 0.07 * price * (1 - price)))
        fee = taker_fee(int(contracts), price)
        numbers.update(contracts=int(contracts),
                       recomputed_fee_dollars=fee,
                       fee_method="kalshi quadratic taker, whole "
                       "contracts at capacity",
                       break_even_probability=round(
                           price + (fee / contracts if contracts
                                    else 0.0), 6))
        if abs(contracts * price + fee - capacity) > max(
                0.01, capacity * 0.05):
            reasons.append("capacity $%.2f is not %d whole "
                           "contracts plus their fee ($%.2f)"
                           % (capacity, contracts,
                              contracts * price + fee))
        prob = intent.get("model_prob")
        if prob is not None and prob <= numbers["break_even_probability"]:
            reasons.append("model %.4f does not clear the "
                           "recomputed break-even %.4f after the "
                           "quadratic fee"
                           % (prob, numbers["break_even_probability"]))
    elif intent.get("lane") == "coins":
        try:
            preset = get_preset(intent.get("fee_preset_id") or "",
                                intent.get("source"))
        except ValueError as e:
            reasons.append("fee preset refused: %s" % e)
            return
        if intent.get("fee_schedule_version") != preset["version"]:
            reasons.append("fee schedule %r is not the dated preset "
                           "%s Risk can recompute"
                           % (intent.get("fee_schedule_version"),
                              preset["version"]))
            return
        kind = intent.get("fee_kind") or "taker"
        fraction = fee_fraction(preset, kind)
        buffer = intent.get("buffer_fraction") or 0.0
        numbers.update(
            recomputed_fee_dollars=round(capacity * fraction * 2, 6),
            fee_method="dated %s %s preset, round trip on capacity"
            % (preset["preset_id"], kind),
            fee_fraction=fraction, buffer_fraction=buffer,
            break_even_price=round(
                price * (1 + fraction + buffer)
                / (1 - fraction - buffer), 6))
    elif intent.get("lane") == "polymarket":
        # Per-market taker schedule, official formula
        # (docs.polymarket.com/trading/fees): shares * rate * p *
        # (1-p), rounded to 5 decimals. A missing rate or an
        # unverified exponent is unknown, and unknown is no trade.
        rate, exponent = (intent.get("fee_rate"),
                          intent.get("fee_exponent"))
        if rate is None or rate < 0 or (exponent is not None
                                        and exponent != 1.0):
            reasons.append("Polymarket fee schedule is unknown or "
                           "unverified (rate %r, exponent %r), so "
                           "no paper capital" % (rate, exponent))
            return
        if not 0 < price < 1:
            reasons.append("Polymarket price %r is not a share price"
                           % price)
            return
        shares = intent.get("quantity")
        if not shares or shares < 1:
            shares = int(capacity
                         / (price + rate * price * (1 - price)))
        fee = round(shares * rate * price * (1.0 - price), 5)
        fee = fee if fee >= 0.00001 else 0.0
        numbers.update(contracts=int(shares),
                       recomputed_fee_dollars=fee,
                       fee_method="Polymarket per-market taker, "
                       "whole shares at capacity",
                       break_even_probability=round(
                           price + (fee / shares if shares else 0.0),
                           6))
        if abs(shares * price + fee - capacity) > max(
                0.01, capacity * 0.05):
            reasons.append("capacity $%.2f is not %d whole shares "
                           "plus their fee ($%.2f)"
                           % (capacity, shares, shares * price + fee))
        prob = intent.get("model_prob")
        if prob is not None and prob <= numbers["break_even_probability"]:
            reasons.append("model %.4f does not clear the "
                           "recomputed break-even %.4f after the "
                           "Polymarket fee"
                           % (prob, numbers["break_even_probability"]))
    else:
        reasons.append("lane %r has no fee schedule Risk can "
                       "recompute" % intent.get("lane"))
        return
    claimed = intent.get("claimed_fee_dollars")
    if claimed is None:
        reasons.append("the intent states no fee for Risk to check")
    elif abs(claimed - numbers["recomputed_fee_dollars"]) > max(
            0.01, abs(numbers["recomputed_fee_dollars"]) * 0.05):
        reasons.append("claimed fee $%.4f is not the recomputed "
                       "$%.4f (%s)"
                       % (claimed, numbers["recomputed_fee_dollars"],
                          numbers["fee_method"]))


def assess_intent(intent, context):
    """Pure independent verdict: (ok, every refusal reason, the
    numbers Risk itself computed)."""
    reasons, numbers = [], {}
    caps, book = context["caps"], context["portfolio"]
    numbers.update(caps=caps, cash_dollars=book["cash_dollars"],
                   vault_dollars=book["vault_dollars"],
                   reserved_dollars=book["reserved_dollars"],
                   spot_book=book["spot_book"])
    if context["stopped"]:
        reasons.append("Emergency Stop is on: no new capital, and "
                       "nothing open is dumped")
    if context["held"]:
        reasons.append(context["hold_reason"])
    proof = context["proof"].get(
        "%s|%s" % (intent.get("variant_id"), intent.get("lane")), {})
    numbers["proof"] = proof.get("numbers", {})
    numbers["proof_size_factor"] = numbers["proof"].get(
        "size_factor", 1.0)
    numbers["evidence_class"] = numbers["proof"].get("evidence_class")
    if not proof.get("ok"):
        reasons.append(proof.get("reason")
                       or "no proof verdict for this variant")
    row = context["registry"].get(str(intent.get("variant_id")))
    if row and intent.get("fee_schedule_version") \
            != row["fee_schedule_version"]:
        reasons.append("intent fee schedule %r is not the schedule "
                       "the variant was proven on (%r)"
                       % (intent.get("fee_schedule_version"),
                          row["fee_schedule_version"]))
    untyped = [k for k in CAP_SETTINGS if caps.get(k) is None]
    if untyped:
        reasons.append("no fake allowance set up: %s" % ", ".join(untyped))
    data_ts, max_age = (intent.get("data_ts"),
                        intent.get("max_data_age_seconds"))
    if data_ts is None or not max_age:
        reasons.append("no data time or freshness limit stated")
    else:
        numbers["data_age_seconds"] = round(context["now"] - data_ts, 3)
        if numbers["data_age_seconds"] > max_age:
            reasons.append("data is %.0f seconds old, over the %.0f "
                           "second limit" % (numbers["data_age_seconds"],
                                             max_age))
        if numbers["data_age_seconds"] < -60:
            reasons.append("data is dated in the future")
    _fees(intent, reasons, numbers)
    adj = (context.get("adjustments") or {}).get(
        str(intent.get("intent_key"))) or {}
    numbers["learning"] = adj.get("numbers", {})
    numbers["learning_size_factor"] = adj.get("size_factor", 1.0)
    if adj.get("bench"):
        reasons.append("exact learning bench: %s"
                       % (adj.get("reason") or "benched band"))
    extra = adj.get("extra_edge") or 0.0
    edge, base = intent.get("edge"), intent.get("base_edge_bar")
    numbers["learning_extra_edge"] = extra
    numbers["judged_edge_bar"] = (round(base + extra, 6)
                                  if base is not None else None)
    # A lane with no edge units (daily coins) cannot be refused by
    # a binary/arb edge penalty; its own Risk economics still judge.
    if extra and edge is not None and base is not None \
            and edge <= base + extra:
        reasons.append(
            "exact learning extra edge %.4f over the base bar "
            "is not cleared by this intent" % extra)
    for name, why in (
            ("expectancy_dollars", "no expectancy after costs"),
             ("max_loss_dollars", "no maximum loss stated"),
            ("correlation_group", "no correlation group named"),
            ("invalidation", "no invalidation named"),
            ("exit_plan", "no exit plan named"),
            ("loss_policy", "no loss policy named")):
        if intent.get(name) in (None, ""):
            reasons.append(why)
    if (intent.get("expectancy_dollars") or 0) <= 0 \
            and intent.get("expectancy_dollars") is not None:
        reasons.append("expectancy after costs is not above zero")
    if (intent.get("uncertainty_dollars") or 0) < 0:
        reasons.append("uncertainty is negative")
    if intent.get("holding_days") is not None \
            and intent["holding_days"] <= 0:
        reasons.append("time tied up is not above zero")
    if not intent.get("holding_days") \
            and not intent.get("expected_dollars_per_day"):
        reasons.append("no time tied up and no expected $/day "
                       "stated, so it cannot be ranked")
    numbers["uncertainty_stated"] = \
        intent.get("uncertainty_dollars") is not None
    policy = intent.get("loss_policy")
    if intent.get("lane") in ("kalshi", "polymarket") and policy \
            and policy != "full_stake":
        reasons.append("a binary is sized at full stake, not %r"
                       % policy)
    if intent.get("lane") == "coins" and policy:
        if context["spot_loss_policy"] not in COIN_LOSS_POLICIES:
            reasons.append("the coin loss policy is untyped in "
                           "settings")
        elif policy != context["spot_loss_policy"]:
            reasons.append("intent loss policy %r is not the typed "
                           "%r" % (policy, context["spot_loss_policy"]))
    group = intent.get("correlation_group")
    numbers["group_reserved_dollars"] = \
        book["group_reserved"].get(group, 0.0)
    if not untyped:
        if (book["cash_dollars"] or 0) <= 0:
            reasons.append("no cash: allowance plus realised, less "
                           "vault and reserved, is $%.2f"
                           % (book["cash_dollars"] or 0))
    if intent.get("expectancy_dollars") is not None \
            and intent.get("holding_days"):
        numbers["expected_dollars_per_day_at_capacity"] = round(
            intent["expectancy_dollars"] / intent["holding_days"], 6)
    elif intent.get("expected_dollars_per_day"):
        numbers["expected_dollars_per_day_at_capacity"] = \
            intent["expected_dollars_per_day"]
    return {"ok": not reasons, "reasons": reasons, "numbers": numbers,
            "intent": intent}


def _score(intent, factor=1.0):
    """Risk-adjusted expected $/day per dollar tied up: expectancy
    less its stated standard error, over time and capacity, times
    the evidence factor -- proof ranks paper, not just sizes it."""
    if intent.get("holding_days"):
        return ((intent["expectancy_dollars"]
                 - (intent.get("uncertainty_dollars") or 0.0))
                / intent["holding_days"]
                / intent["capacity_dollars"] * factor)
    return (float(intent.get("expected_dollars_per_day") or 0.0)
            / intent["capacity_dollars"] * factor)


def _sizing_money(value):
    """A sizing-record number in plain money words, or '?' when
    the record does not carry it -- never an invented figure."""
    try:
        return "%.4f" % float(value)
    except (TypeError, ValueError):
        return "?"


def plan_allocations(assessed, context):
    """One cross-lane cycle, pure. Best first, meaningful or $0,
    no fixed pots, no first-come, no daily-loss stop.

    An intent carrying a sizing dict (sizing.py) is allocated by
    that worker's verdict: its dollars are its own capacity,
    bound only by its OWN platform's cash remaining in this
    cycle -- the sizing worker already sized it from the
    family's measured record against that platform's cash, so
    no proof factor, learning factor or unified-cash bound is
    applied a second time here (the governor principle: the
    worker that measured the record decides the size; a fixed
    factor stacked on top is how the old path both blew up one
    pick to a whole platform and shrank the rest to pennies).
    Sized intents also rank at factor 1.0. Intents without a
    sizing dict keep every line of the room math below."""
    caps, book = context["caps"], context["portfolio"]

    def rank_score(a):
        if not a["ok"]:
            return -math.inf
        if a["intent"].get("sizing"):
            return _score(a["intent"])
        return _score(a["intent"], a["numbers"].get(
            "proof_size_factor", 1.0))

    ranked = sorted(
        assessed,
        key=lambda a: (rank_score(a),
                       a["numbers"].get(
                           "expected_dollars_per_day_at_capacity")
                       or 0.0),
        reverse=True)
    cash = book["cash_dollars"] or 0.0
    platform_cash = dict(book.get("platform_cash") or {})
    groups = dict(book["group_reserved"])
    out = []
    for rank, a in enumerate(ranked, 1):
        intent = a["intent"]
        row = {"intent_key": intent.get("intent_key"), "rank": rank,
               "dollars": 0.0, "expected_dollars_per_day": 0.0,
               "score": None, "reason": "", "numbers": {}}
        if not a["ok"]:
            row["reason"] = "$0: " + "; ".join(a["reasons"])
            out.append(row)
            continue
        row["score"] = _score(intent) if intent.get("sizing") \
            else _score(intent, a["numbers"].get(
                "proof_size_factor", 1.0))
        if row["score"] <= 0:
            row["reason"] = ("$0: expectancy does not clear its own "
                             "uncertainty")
            out.append(row)
            continue
        group = intent["correlation_group"]
        sizing = intent.get("sizing")
        if sizing:
            # Sized by the sizing worker: the only bounds left
            # are the intent's own capacity (the worker's
            # dollars) and this platform's cash remaining in
            # the cycle, tracked per platform as sized
            # allocations land. The venue minimum was already
            # enforced by the worker, so the dust check below
            # does not apply to a sized intent.
            own = float(intent["capacity_dollars"])
            platform = platform_of_lane(intent.get("lane"))
            remaining = platform_cash.get(platform)
            room = {"own_capacity": own,
                    "cash": float(remaining)
                    if remaining is not None else 0.0}
            if not sizing.get("sized"):
                dollars = 0.0
            else:
                dollars = round(max(0.0, min(room.values())), 6)
            at_capacity = a["numbers"].get(
                "expected_dollars_per_day_at_capacity") or 0.0
            per_day = (at_capacity * dollars
                       / intent["capacity_dollars"]) if dollars \
                else 0.0
            fam = sizing.get("family") or {}
            fam_n = fam.get("n", fam.get("trades"))
            fam_mu = fam.get("mean", fam.get(
                "mu", fam.get("expectancy_after_costs")))
            fam_adj = fam.get("mu_adj", fam.get(
                "expectancy_lower_bound", fam.get("lower_bound")))
            bound = ("family record"
                     if min(room, key=room.get) == "own_capacity"
                     else "platform cash")
            row["numbers"] = {
                "room": room, "sizing": sizing,
                "judged_edge_bar": a["numbers"].get("judged_edge_bar"),
                "learning_extra_edge": a["numbers"].get(
                    "learning_extra_edge"),
                "learning": a["numbers"].get("learning"),
                "meaningful_bar_per_day": context["proof_bars"].get(
                    intent.get("lane")),
                "minimum_allocation":
                caps["risk_min_allocation_dollars"]}
            if not sizing.get("sized"):
                row["reason"] = "$0: " + (
                    sizing.get("reason")
                    or "the sizing worker stood this family down "
                    "on its measured record")
            else:
                row.update(
                    dollars=dollars,
                    expected_dollars_per_day=round(per_day, 6),
                    reason="$%.2f: sized by the %s family record "
                    "(n=%s, expectancy $%s a dollar after fees, "
                    "lower bound $%s), bound by %s"
                    % (dollars, intent.get("variant_id") or "?",
                       fam_n if fam_n is not None else "?",
                       _sizing_money(fam_mu),
                       _sizing_money(fam_adj), bound))
            if dollars:
                cash -= dollars
                if platform is not None:
                    platform_cash[platform] = round(
                        (platform_cash.get(platform) or 0.0)
                        - dollars, 6)
                groups[group] = groups.get(group, 0.0) + dollars
            out.append(row)
            continue
        already = max(0.0, groups.get(group, 0.0))
        own = float(intent["capacity_dollars"])
        shared_factor = own / (own + already) if already and own else 1.0
        room = {"own_capacity": own, "cash": cash,
                "shared_bet_context": own * shared_factor,
                "learning": own * (a["numbers"].get("learning_size_factor")
                   if a["numbers"].get("learning_size_factor") is not None else 1.0),
                "evidence": own * a["numbers"].get("proof_size_factor", 1.0)}
        dollars = round(max(0.0, min(room.values())), 6)
        at_capacity = a["numbers"].get(
            "expected_dollars_per_day_at_capacity") or 0.0
        per_day = (at_capacity * dollars
                   / intent["capacity_dollars"]) if dollars else 0.0
        bar = context["proof_bars"].get(intent.get("lane"))
        row["numbers"] = {"room": room,
                          "judged_edge_bar": a["numbers"].get("judged_edge_bar"),
                          "learning_extra_edge": a["numbers"].get("learning_extra_edge"),
                          "learning": a["numbers"].get("learning"),
                          "meaningful_bar_per_day": bar,
                          "minimum_allocation":
                          caps["risk_min_allocation_dollars"]}
        if dollars < caps["risk_min_allocation_dollars"]:
            row["reason"] = (
                "$0, dust: $%.2f is under the $%.2f minimum "
                "allocation; the lane's %s/day proof bar ranks "
                "evidence and does not zero paper trades"
                % (dollars, caps["risk_min_allocation_dollars"],
                   ("$%.2f" % bar) if bar else "untyped"))
            out.append(row)
            continue
        row.update(dollars=dollars,
                   expected_dollars_per_day=round(per_day, 6),
                   reason="$%.2f: best-first in this lane's cycle this "
                   "cycle, expected $%.4f/day after costs%s, "
                   "%s evidence at %.0f%% size, bound by %s"
                   % (dollars, per_day,
                      " over %g day(s) tied up"
                      % intent["holding_days"]
                      if intent.get("holding_days") else "",
                      a["numbers"].get("evidence_class") or "unproven",
                      a["numbers"].get("proof_size_factor", 1.0) * 100,
                      min(room, key=room.get)))
        cash -= dollars
        groups[group] = groups.get(group, 0.0) + dollars
        out.append(row)
    return out


def _assess_work(item):
    return assess_intent(item["intent"], item["context"])


def allocate(farm, intents, now=None, cycle_key=None):
    """Risk verdicts in duplicate workers under the risk lead,
    then the one allocator and every row written in the main
    thread. Returns the allocations; writes no money table."""
    now = time.time() if now is None else now
    intents = [make_intent(**i) for i in intents]
    if not intents:
        return {"cycle_key": cycle_key, "allocations": [],
                "hive": None}
    cycle_key = cycle_key or "cycle-%s" % now
    context = risk_context(farm, intents, now)

    def record(results):
        assessed = [r.value for r in results]
        planned = plan_allocations(assessed, context)
        by_key = {p["intent_key"]: p for p in planned}
        for a in assessed:
            intent = a["intent"]
            farm.ex(
                "INSERT OR IGNORE INTO capital_intents(intent_key,"
                "cycle_key,ts,variant_id,lane,symbol,side,price,"
                "fee_schedule_version,capacity_dollars,"
                "expectancy_dollars,uncertainty_dollars,"
                "holding_days,data_ts,correlation_group,intent) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (intent["intent_key"], cycle_key, now,
                 intent.get("variant_id"), intent.get("lane"),
                 intent.get("symbol"), intent.get("side"),
                 intent.get("price"),
                 intent.get("fee_schedule_version"),
                 intent.get("capacity_dollars"),
                 intent.get("expectancy_dollars"),
                 intent.get("uncertainty_dollars"),
                 intent.get("holding_days"), intent.get("data_ts"),
                 intent.get("correlation_group"),
                 json.dumps(intent, default=str)))
            intent_id = farm.one(
                "SELECT id FROM capital_intents WHERE intent_key=?",
                (intent["intent_key"],))["id"]
            farm.ex("INSERT OR REPLACE INTO risk_decisions("
                    "intent_id,cycle_key,ts,ok,reasons,numbers) "
                    "VALUES(?,?,?,?,?,?)",
                    (intent_id, cycle_key, now, 1 if a["ok"] else 0,
                     json.dumps(a["reasons"]),
                     json.dumps(a["numbers"], default=str)))
            p = by_key[intent["intent_key"]]
            p["intent_id"] = intent_id
            p["risk_ok"] = a["ok"]
            p["risk_reasons"] = a["reasons"]
            farm.ex("INSERT OR REPLACE INTO capital_allocations("
                    "intent_id,cycle_key,ts,rank,dollars,"
                    "expected_dollars_per_day,score,reason,numbers) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (intent_id, cycle_key, now, p["rank"],
                     p["dollars"], p["expected_dollars_per_day"],
                     p["score"], p["reason"],
                     json.dumps(p["numbers"], default=str)))
        return {"cycle_key": cycle_key,
                "allocations": planned,
                "dollars": round(sum(p["dollars"] for p in planned), 6)}

    job = hive.run_job(
        farm, "risk", "risk-and-allocate",
        [{"key": i["intent_key"], "intent": i, "context": context}
         for i in intents],
        _assess_work, now=now,
        # A bad intent must still reach Risk and leave a $0 row,
        # so data-check only proves the item is the intent it says.
        data_check=lambda item: hive.Verdict(
            item["key"] == item["intent"].get("intent_key"),
            "Item key is the intent key; Risk judges the rest."),
        safety=lambda item: hive.Verdict(
            True, "Risk judges capital only; shadow recording "
            "already happened and no money table is written here."),
        record=record,
        summarize=lambda item: {
            k: item["intent"].get(k) for k in
            ("intent_key", "variant_id", "lane", "symbol",
             "capacity_dollars", "expectancy_dollars",
             "holding_days", "data_ts")})
    if job["state"] != "done":
        raise RuntimeError("Risk job %s: %s"
                           % (job["state"], job["reason"]))
    return {"cycle_key": cycle_key,
            "allocations": job["record"]["allocations"],
            "dollars": job["record"]["dollars"],
            "hive": hive.job_summary(job)}
