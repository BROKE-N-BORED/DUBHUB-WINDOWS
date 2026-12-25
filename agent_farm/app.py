"""DUBHUB window. One home screen, three other screens, nothing else.

Home answers, without scrolling at 1366x768: is it running, what is
the fake money worth, what trades are open, what is the hive doing,
and where do I tell it what to do. Trades, Work and Settings hold
the rest. Technical detail lives behind one "Show details" button
in Settings.

Data comes from ``agent_farm.home_state.get_home_state`` (the one
allowance in money.py) and the one coordinator in coordinator.py.
Bounded direct queries below are only an emergency fallback if that
read ever fails, and the details screen says so. Presentation only:
this file never invents a price, a profit or an edge, and questions
in the chat box never trade.
"""
import inspect
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import Qt, QSettings, QThread, QTimer, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMessageBox,
    QCheckBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSlider, QStackedWidget,
    QVBoxLayout, QWidget)

from .core import (VERSION, Coordinator, Farm, OllamaClient, OllamaError,
                   approval_confirmation, approve, classify_request,
                   ram_status, reject_approval)
from .theme import STYLE, GlassPanel, HiveView, backdrop, stylesheet
from .timeutil import parse_saved_time, timezone_name
from .plain import (age_text, existing_trades, format_time, plain_error,
                    plain_reason, plain_symbol, plural)
from .trading import POLL_SECONDS
from .watcher import (history_between_polls, phase2_between_polls,
                      polymarket_between_polls)
from .home_state import get_home_state
from .money import (JOSHUA_VAULT_PCT, change_fake_amount,
                    ensure_vault_pct, finished_trade_math,
                    start_fake_money, unified_money, vault_status)
from .visual_data import load_learning, load_live_work, load_visual
from .visual import (BaseDetail, DetailPanel, EquityChart, GapGauge,
                     HiveLive, LearningMap, LiveChart, LiveStrip, MoneyBar,
                     LossChart, OpenTradePanel, RefusedShield, Tape, TradeDetail,
                     TradeTiles, WindowsPanel, WorkLivePanel, trade_outcomes,
                     trade_value, valuation_words, value_label)
from .visual import ago as visual_ago
from .coordinator import coordinator as hive_coordinator
from .phone_deck import DeckError, PhoneDeck
from .platform_layer import IS_WINDOWS, default_data_dir, open_path
from .qr import qr_pixmap

__all__ = ["Window", "main", "STYLE", "load_state", "data_dir"]

APP_TITLE = "DUBHUB"
AUTO_REFRESH_SECONDS = 10
SCREENS = ("Home", "Trades", "Accounts", "Learning", "Work",
           "Settings")
LANE_LABELS = {"kalshi": "Kalshi", "coins": "Coins",
               "polymarket": "Polymarket", "gaps": "Price gaps"}
LANE_FILTERS = (("all", "All"), ("kalshi", "Kalshi"), ("coins", "Coins"),
                ("polymarket", "Polymarket"), ("gaps", "Price gaps"))
# The exact state keys Home hands the money bar.  Every key the
# bar reads must be in this list: a key dropped here once made
# the bar read vault_sweeps_on as missing and print "sweeps are
# off" while sweeps were on.  Tests build the bar's data with
# this same list, through the real wiring.
_HOME_MONEY_KEYS = (
    "started", "worth", "cash", "waiting", "in_trades", "vault",
    "finished", "open_result", "partial_result",
    "reconciliation_problem", "prices_stale", "price_age_seconds",
    "finished_summary", "vault_sweeps_on", "vault_pct_origin",
    "vault_chosen")


# -- small helpers -------------------------------------------------------

def _text(body, name=None):
    label = QLabel(body)
    label.setWordWrap(True)
    if name:
        label.setObjectName(name)
    return label


def _money(value):
    if value is None:
        return "—"
    value = float(value)
    return ("-$" if value < 0 else "$") + format(abs(value), ",.2f")


def _signed(value):
    if value is None:
        return "—"
    value = float(value)
    return ("+$" + format(value, ",.2f") if value > 0 else _money(value))


def _result_words(value):
    value = float(value or 0)
    if value > 0:
        return "made " + _money(value)
    if value < 0:
        return "lost " + _money(abs(value))
    return "$0.00"


def _saved_when(value):
    """A saved time in this computer's clock, zone named.  Text
    that is not a time at all is shown as saved, never shifted."""
    ts = parse_saved_time(value)
    return (format_time(ts, with_date=True, with_zone=True)
            if ts is not None else str(value or ""))


def _card(name="card", margins=(14, 10, 14, 12)):
    frame = QFrame()
    frame.setObjectName(name)
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(*margins)
    lay.setSpacing(5)
    return frame, lay


def _scroll(widget):
    widget.setMinimumSize(0, 0)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setMinimumSize(0, 0)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
    scroll.setWidget(widget)
    return scroll


def _clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()
        elif item.layout() is not None:
            _clear(item.layout())


def _open_path(value):
    path = Path(str(value or "")).expanduser()
    if not path.exists():
        return False
    open_path(path if path.is_dir() else path.parent)
    return True


def _short_path(value):
    if not value:
        return ""
    path = Path(str(value))
    return path.name or str(path)


def _call_optional(fn, by_count):
    """Call another lane's helper without assuming its exact shape."""
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        count = len(params)
    except (TypeError, ValueError):
        count = max(by_count)
    if count not in by_count:
        count = min(by_count, key=lambda n: abs(n - count))
    return fn(*by_count[count])


def _result_text(result, done="Done."):
    if isinstance(result, dict):
        text = (result.get("text") or result.get("summary")
                or result.get("reason") or result.get("detail")
                or result.get("message") or "")
        if text:
            return _clean(str(text))
        return done if result.get("ok", True) else "That did not work."
    if result is None or result is True:
        return done
    if result is False:
        return "That did not work."
    return _clean(str(result))


_TICKER = re.compile(r"\bKX[A-Z0-9]{2,}(?:-[A-Z0-9.]+)*\b")


def _clean(text, limit=None):
    """User-facing text: DUBHUB, no internal jargon, no raw IDs."""
    out = str(text or "")
    out = out.replace("Agent Farm", "DUBHUB").replace("agent farm", "DUBHUB")
    out = re.sub(r"(?i)\bshadow[- ]?(kalshi|tests?|picks?|trades?)?\b",
                 lambda m: (m.group(1) or "test").capitalize()
                 if (m.group(1) or "").lower() == "kalshi" else "test", out)
    out = _TICKER.sub("a Bitcoin market", out)
    out = re.sub(r"(?:/[\w.\-]+){2,}/?", " the output folder ", out)
    out = out.replace("waiting in Approvals", "waiting on Work")
    out = out.replace("in Approvals", "on Work")
    out = re.sub(r"\b\d{7,}\b", "", out)          # raw numeric market ids
    out = re.sub(r"(?i)\bdynamic swarm:\s*", "", out)
    out = re.sub(r"(?i)\bevidence-sized:?\s*", "", out)
    out = re.sub(r"(?i)\bpaper money in,?\s*", "", out)
    out = re.sub(r"\s+", " ", out).strip(" ·,;")
    if limit and len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(" ·,;") + "…"
    return out


def _lane_key(raw):
    low = str(raw or "").lower()
    if "polymarket" in low:
        return "polymarket"
    if "gap" in low or "arb" in low:
        return "gaps"
    if "coin" in low or "spot" in low or "crypto" in low:
        return "coins"
    return "kalshi"


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args)
    except Exception:
        return []


def _one(farm, sql, args=()):
    rows = _rows(farm, sql, args)
    return rows[0] if rows else {}


def _json(value, fallback=None):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "")
    except Exception:
        return {} if fallback is None else fallback


def _num(*values):
    for value in values:
        if value is None or value == "":
            continue
        try:
            out = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(out):
            return out
    return None


# -- state: home_state when present, bounded DB queries otherwise -------

def _trade_label(farm, row):
    symbol = str(row.get("symbol") or "")
    lane = _lane_key(row.get("lane"))
    if lane == "polymarket":
        market = _one(farm, "SELECT question FROM polymarket_markets "
                            "WHERE market_id=?", (symbol,))
        if market.get("question"):
            return str(market["question"]).rstrip("?")
        # The question is inside the saved reason on older rows.
        m = re.search(r"--\s*(.+?\?)", str(row.get("reason") or ""))
        if m:
            return m.group(1).rstrip("?")
        return "Polymarket market"
    label = plain_symbol(symbol)
    return _clean(label) if label else "Trade"


def _plan_words(row):
    plan = _json(row.get("plan"))
    if not isinstance(plan, dict):
        plan = {}
    bits = []
    stop_pct = _num(plan.get("stop_loss_pct"))
    stop_dollars = _num(plan.get("stop_loss_dollars"),
                        plan.get("max_loss_dollars"), row.get("max_loss"))
    profit_pct = _num(plan.get("profit_pct"))
    profit_dollars = _num(plan.get("profit_dollars"))
    if stop_pct:
        bits.append("gets out if it drops %.1f%%%s" % (
            stop_pct, " (about %s)" % _money(stop_dollars)
            if stop_dollars else ""))
    elif stop_dollars:
        bits.append("most it can lose %s" % _money(stop_dollars))
    if profit_pct:
        bits.append("takes profit at +%.1f%%%s" % (
            profit_pct, " (about %s)" % _money(profit_dollars)
            if profit_dollars else ""))
    exit_plan = str(plan.get("exit_plan") or "")
    if "97" in exit_plan:
        bits.append("sells early if a buyer offers 97¢ or better, "
                    "otherwise waits for the result")
    elif exit_plan and not bits:
        bits.append(_clean(exit_plan, 140).rstrip("."))
    bits.append("planned sells happen by themselves")
    own = plan.get("own_settings") if isinstance(plan.get("own_settings"), dict) else {}
    if own:
        bits.append("this trade only: $%.2f size%s%s" % (
            float(own.get("size_dollars") or row.get("dollars") or 0),
            ", bar %.4f" % float(own["bar"]) if own.get("bar") is not None else "",
            ", learning size %.0f%%" % (100*float(own["learning_factor"])) if own.get("learning_factor") is not None else ""))
        trail = own.get("learning_trail") or {}
        if trail.get("records_reviewed"):
            bits.append("%d finished record(s) reviewed; %s; %s" % (len(trail["records_reviewed"]), trail.get("pattern") or "", trail.get("correction") or ""))
    return "Plan: " + " · ".join(bits) + "."


def _why_words(row):
    state = str(row.get("state") or "")
    reason = str(row.get("reason") or "")
    if state in ("refused", "no_fill"):
        m = re.search(r"edge after fees (-?[\d.]+)% is below its "
                      r"([\d.]+)% bar", reason)
        if m:
            edge = float(m.group(1))
            return ("Passed on: after fees it looked %.2f%% %s than "
                    "fair, and this trade needed %s%% better."
                    % (abs(edge), "worse" if edge < 0 else "better",
                       m.group(2)))
        if "clearance" in reason.lower():
            return ("Passed on: the move would not cover both fees, the "
                    "spread and a safety margin.")
        m = re.search(r"Too late for this pick: (\d+) seconds left, and "
                      r"this pick needs about (\d+) seconds", reason)
        if m:
            return ("Passed on: too late to enter safely — %s seconds "
                    "left, this trade needed about %s to buy, watch "
                    "and get out." % m.groups())
        if "consecutive-loss brake" in reason.lower():
            m = re.search(r"(\d+) .*?trades lost in a row.*?rests about "
                          r"(\d+) more seconds", reason)
            return ("Passed on: %s trades in this lane lost in a row, so "
                    "it rests about %s minutes. Other lanes keep "
                    "running." % (m.group(1), max(1, int(m.group(2)) // 60))
                    if m else "Passed on: this lane is resting after a "
                              "run of losses. Other lanes keep running.")
        if "above its pullback entry" in reason:
            return ("Passed on: the trend was real but the price was "
                    "already above the entry this trade needed. Judged "
                    "again on fresh prices.")
        if "downtrend" in reason.lower() or "unclear" in reason.lower():
            return "Passed on: the market did not look right for a buy."
        return "Passed on: " + plain_reason(reason, state)
    prob = _num(row.get("calibrated_prob"), row.get("model_prob"))
    price = _num(row.get("avg_price"), row.get("price"))
    side = str(row.get("side") or "").strip().title()
    if prob and price and price < 1.5:
        return ("Why: bought %s at %.0f¢. DUBHUB estimated %.0f%% "
                "— an estimate, not the result."
                % (side or "in", price * 100, prob * 100))
    if reason.startswith("Holding:"):
        m = re.search(r"\$([\d.]+) fees", reason)
        return ("Why: bought and holding under its own plan%s."
                % (" · fees so far $%.2f" % float(m.group(1)) if m else ""))
    if "REGIME_INVALID" in reason:
        return ("Why it ended: the market turned against the plan, "
                "so it sold by itself.")
    if "campaign closed" in reason.lower():
        return "Why it ended: its own plan finished the trade."
    cleaned = _clean(reason, 180)
    return ("Why: " + cleaned) if cleaned else ""


def _pct_words(v):
    return None if v is None else "%.0f%%" % (float(v) * 100)


def _row_numbers(row):
    raw = (row or {}).get("numbers")
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def _chance_fields(row):
    """This trade's own chance numbers, exactly as recorded when it
    was decided -- never rebuilt, never invented.  A value the record
    does not hold comes back as 'not recorded'."""
    lane = _lane_key(row.get("lane"))
    out = {"chance_model": None, "chance_market": None,
           "chance_corrected": None, "chance_line": "",
           "why_lines": [], "contract_line": ""}
    if lane == "coins":
        out["chance_line"] = (
            "No win percent: a coin trade is not a yes/no bet. It "
            "makes money only if the price rises enough to cover fees.")
        return out
    if lane == "gaps":
        out["chance_line"] = (
            "No win percent: both sides were bought together, so it "
            "never depended on guessing a direction.")
        return out
    model = _num(row.get("model_prob"))
    corrected = _num(row.get("calibrated_prob"))
    market = _num(row.get("price"))
    if market is not None and not 0 < market < 1:
        market = None
    out.update(chance_model=model, chance_market=market,
               chance_corrected=corrected)
    out["chance_line"] = "Chance to win: model said %s · market price said %s · corrected to %s" % (
        _pct_words(model) or "not recorded",
        _pct_words(market) or "not recorded",
        _pct_words(corrected) if corrected is not None else "not recorded")
    out["chance_short"] = "Win chance — model %s · market %s · corrected %s" % (
        _pct_words(model) or "not recorded",
        _pct_words(market) or "not recorded",
        _pct_words(corrected) if corrected is not None else "not recorded")
    nums = _row_numbers(row)
    side = str(row.get("side") or "").strip().title()
    lines = []
    if lane == "polymarket":
        sig = nums.get("signal") or {}
        spot, strike = _num(sig.get("spot")), _num(sig.get("strike"))
        days, vol = _num(sig.get("days")), _num(sig.get("vol_daily"))
        ask = _num(sig.get("book_ask"), row.get("price"))
        if spot is not None and strike is not None:
            asset = str(sig.get("asset") or "Bitcoin")
            lines.append("%s was %s — %s the %s line — with %s left." % (
                asset, _money(spot),
                "%s %s" % (_money(abs(spot - strike)),
                           "above" if spot >= strike else "below"),
                _money(strike),
                ("about %s hours" % format(days * 24, ",.0f")) if days
                else "time not recorded"))
        if ask is not None and side in ("Yes", "No"):
            lines.append("It bought %s at %.0f¢. Each contract pays $1 if %s is right." % (
                side, ask * 100, side))
        if vol:
            lines.append("Recent price swings: about %.1f%% a day, from real saved prices." % (vol * 100))
        edge = _num(row.get("edge"))
        exp = _num(row.get("expected"))
        if edge is not None:
            lines.append("Edge after fees: about %.1f¢ a contract%s." % (
                edge * 100,
                " · expected %s on this size" % _signed(exp) if exp else ""))
    else:
        spot, target = _num(nums.get("spot")), _num(nums.get("target"))
        secs = _num(nums.get("seconds_left"))
        vol = _num(nums.get("volatility"))
        if spot is not None and target is not None:
            lines.append("Bitcoin was %s — %s the %s target — with %s left." % (
                _money(spot),
                "%s %s" % (_money(abs(spot - target)),
                           "above" if spot >= target else "below"),
                _money(target),
                ("%d minutes" % round(secs / 60)) if secs else "time not recorded"))
        if market is not None and side in ("Yes", "No"):
            lines.append("It bought %s at %.0f¢. Each contract pays $1 if %s is right." % (
                side, market * 100, side))
        if vol:
            lines.append("Recent price swings (volatility): %.2f%% a minute, from real saved prices." % (vol * 100))
        plain_nums = nums.get("pick_numbers_plain")
        if plain_nums:
            lines.append(str(plain_nums))
    # Steering, when the graded record judged this pick's band:
    # the pulled-to-price (or gap-kept) sentence is part of why
    # this pick was or was not trusted, so it always fits inside
    # the why lines' cap.
    steering = (nums.get("band_calibration") or {}).get(
        "steering") or {}
    if steering.get("verdict") in ("pulled", "trusted") \
            and steering.get("plain"):
        lines = lines[:3] + [str(steering["plain"])]
    out["why_lines"] = lines[:4]
    # Plain contract math: contracts, cents each, dollars in/out.
    filled = _num(row.get("filled"), row.get("contracts"))
    px = _num(row.get("avg_price"), row.get("price"))
    if filled and px and 0 < px < 1.5:
        cost = float(row.get("dollars") or 0)
        fee = float(row.get("fee") or 0)
        head = ("Bought %s contracts at %.0f¢ each = %s in (fee %s). "
                "Each contract pays $1 if right, so a win pays %s and a loss pays $0." % (
                    format(filled, ",.0f"), px * 100, _money(cost),
                    _money(fee), _money(filled)))
        out["contract_line"] = head
    return out


def _unified_cached(farm, now):
    cache=getattr(farm,"_dubhub_unified_cache",None)
    if cache and cache[0]==now: return cache[1]
    try:
        with farm.lock: m=unified_money(farm.db,now=now)
    except Exception: m=None
    try: farm._dubhub_unified_cache=(now,m)
    except Exception: pass
    return m

def _position_for_pick(farm,row,now):
    m=_unified_cached(farm,now)
    for p in (m or {}).get("positions") or []:
        if p.get("kind")=="campaign" and any(r.get("id")==row.get("id") for r in p.get("rows") or []): return p
        if p.get("kind")=="pick" and (p.get("row") or {}).get("id")==row.get("id"): return p
    return None

def _valuation_fields(p):
    if not p: return {}
    return {k:p.get(k) for k in ("sell_now","price_ts","price_source","price_age_seconds","stale","executable","valuation_state","valuation_note","quantity","sellable","unsellable","exit_fees","best_bid","close_ts","known")}

def _arb_trade(row, position=None):
    done=row.get("state")!="OPEN"; cost=float(row.get("buy_cost") or 0)
    d={"id":row.get("id"),"kind":"arb","lane":"gaps","raw_lane":"price_gaps","lane_label":"Price gaps",
       "label":"Bitcoin Yes+No pair" if "Yes+No" in str(row.get("direction") or "") else "%s price gap"%plain_symbol(row.get("product")),
       "side":"","state":"settled" if done else "open","cost":cost,
       "worth":(position or {}).get("value") if position else None,
       "worth_note":(position or {}).get("valuation_note") or "",
       "pnl":float(row.get("net") or 0) if done else None,"ts":row.get("ts"),
       "why":_clean(row.get("reason"),220),"plan":"Both sides together; planned finish is automatic.",
       "detail":"","fees":float(row.get("buy_fee") or 0)+float(row.get("sell_fee") or 0),
       "got_back":cost+float(row.get("net") or 0) if done else None,"got_back_derived":done,
       "filled":row.get("quantity"),"remaining":row.get("quantity") if not done else 0,
       "avg_price":row.get("buy_vwap"),"ends":(position or {}).get("close_ts"),
       "bought":cost,"waiting":0.0,"in_value":(position or {}).get("in_value"),
       "symbol":row.get("product"),"price_known":(position or {}).get("known",True),
       "chance_line":"No win percent: both sides were bought together, so it never depended on guessing a direction.",
       "why_lines":[],"contract_line":""}
    d.update(_valuation_fields(position)); return d

def _campaign_trade(row, position=None):
    done=str(row.get("state") or "").upper()=="CLOSED"; cost=float(row.get("start_money") or 0)
    pnl=float(row.get("cash") or 0)+float(row.get("vault") or 0)-cost if done else None
    d={"id":None,"campaign_id":row.get("id"),"kind":"campaign","lane":"coins","raw_lane":"coins","lane_label":"Coins",
       "label":plain_symbol(row.get("product")),"side":"","state":"settled" if done else "open","cost":cost,
       "worth":(position or {}).get("value") if position else None,"worth_note":(position or {}).get("valuation_note") or "",
       "pnl":pnl,"ts":row.get("last_ts") or row.get("started"),"why":_clean(row.get("close_reason"),220),
       "plan":"Its own goal, loss limit and time limit; planned sells are automatic.","detail":"",
       "fees":float(row.get("fees") or 0),"got_back":cost+pnl if done else None,"got_back_derived":False,
       "filled":None,"remaining":None,"avg_price":None,"ends":row.get("ends"),
       "bought":(position or {}).get("bought",0.0),"waiting":(position or {}).get("waiting",0.0),
       "in_value":(position or {}).get("in_value"),"symbol":row.get("product"),
       "price_known":(position or {}).get("known",True),
       "chance_line":"No win percent: a coin trade is not a yes/no bet. It makes money only if the price rises enough to cover fees.",
       "why_lines":["This trade's money came from your one fake account, and what it got back went back into your cash."],
       "contract_line":""}
    d.update(_valuation_fields(position)); return d

def _trade_from_row(farm, row, now):
    lane = _lane_key(row.get("lane"))
    filled = float(row.get("filled") or 0)
    left = filled if row.get("remaining") is None else float(row["remaining"])
    cost = float(row.get("dollars") or 0)
    math_ = {}
    if row.get("state") == "settled":
        # Finished: the original money in, never scaled by what is
        # left (nothing is left, which once showed $0 in).
        math_ = finished_trade_math(row)
        cost = math_["cost"]
    elif filled and row.get("avg_price") is not None:
        cost = ((filled * float(row["avg_price"]) + float(row.get("fee") or 0))
                * left / filled)
    worth, worth_note, position = None, "", None
    if row.get("state") in ("open", "pending"):
        position = _position_for_pick(farm, row, now)
        if position:
            cost=position["cost"]; worth=position["value"]
            worth_note=position.get("valuation_note") or ""
    out = {
        "id": row.get("id"), "lane": lane,
        "lane_label": LANE_LABELS[lane],
        "label": _trade_label(farm, row),
        "side": ("" if str(row.get("side") or "").lower() == "long"
                         else str(row.get("side") or "").strip().title()),
        "state": str(row.get("state") or ""),
        "cost": cost, "worth": worth, "worth_note": worth_note,
        "pnl": _num(row.get("pnl")),
        "ts": _num(row.get("outcome_ts"), row.get("fill_ts"),
                   row.get("created")),
        "why": _why_words(row), "plan": _plan_words(row),
        "detail": _clean(row.get("reason"), 200),
        "fees": math_.get("fees", float(row.get("fee") or 0)),
        "got_back": math_.get("got_back"),
        "got_back_derived": math_.get("got_back_derived", False),
        "filled": filled or None, "remaining": row.get("remaining"),
        "avg_price": row.get("avg_price"), "ends": None,
        "bought": position.get("bought") if position else (cost if filled else 0.0),
        "waiting": position.get("waiting") if position else (cost if not filled and row.get("state")=="pending" else 0.0),
        "in_value": position.get("in_value") if position else None,
        "raw_lane": row.get("lane"), "kind": (position or {}).get("kind","pick"),
        "symbol": row.get("symbol"), "price_known": (position or {}).get("known", True),
        "campaign_id": ((position or {}).get("campaign") or {}).get("id"),
    }
    out.update(_valuation_fields(position))
    if position and position.get("close_ts"): out["ends"]=position["close_ts"]
    out.update(_chance_fields(row))
    if out["contract_line"] and worth is not None:
        out["contract_line"] += (" Worth now %s at the best real buyer — "
                                 "selling now pays about that, exit fee already out."
                                 % _money(worth))
    if out["contract_line"] and row.get("state") == "settled":
        out["contract_line"] += " It got back %s · result %s." % (
            _money(out.get("got_back") or 0), _signed(out.get("pnl") or 0))
    return out



def _lane_rows(farm, now):
    """Four plain lanes from the heartbeats, newest fact first."""
    beats = {r["lane"]: r for r in _rows(farm, "SELECT * FROM lane_heartbeat")}
    groups = {"kalshi": ("kalshi-15m", "kalshi-longer", "kalshi-5m"),
               "coins": ("coins",), "polymarket": ("polymarket",),
               "gaps": ("gaps",)}
    out = []
    for key, names in groups.items():
        rows = [beats[n] for n in names if n in beats]
        newest = max(rows, key=lambda r: r.get("last_check") or 0) \
            if rows else None
        if newest is None:
            out.append({"key": key, "label": LANE_LABELS[key], "ok": False,
                        "last_ts": None, "line": "not checked yet"})
            continue
        ts = _num(newest.get("last_check"))
        age = now - ts if ts else None
        fresh = age is not None and age < 15 * 60
        detail = _clean(re.split(r"[;.] ", str(newest.get("detail") or ""))[0], 100)
        when = ("%s ago" % age_text(age)) if age is not None else ""
        out.append({"key": key, "label": LANE_LABELS[key],
                    "ok": bool(fresh and newest.get("status") != "error"),
                    "last_ts": ts, "when": when,
                    "line": detail or "checked",
                    "status": str(newest.get("status") or "")})
    return out


def _approvals(farm):
    """Only decisions that are really decisions.

    A no-change memory note (``extra_edge = 0.000``) is not work for
    the user; it stays in the record and in Settings details.
    """
    rows = _rows(farm, "SELECT * FROM approvals WHERE status='waiting' "
                       "ORDER BY id")
    real, no_change = [], 0
    for row in rows:
        if re.search(r"extra_edge\s*=\s*0\.000\b",
                     str(row.get("detail") or "")):
            no_change += 1
        else:
            real.append(row)
    return real, no_change


def _jobs(farm):
    """Real coordinator jobs first; older saved runs stay visible."""
    out = []
    try:
        out = [_job_words(r) for r in hive_coordinator(farm).jobs(30)]
    except Exception:
        out = []
    for run in _rows(farm, "SELECT * FROM runs ORDER BY id DESC LIMIT 20"):
        tasks = _rows(farm, "SELECT * FROM tasks WHERE run_id=? ORDER BY id",
                      (run["id"],))
        outputs = [t["output_path"] for t in tasks if t.get("output_path")]
        out.append({
            "title": _clean(run.get("request"), 120) or "Job",
            "status": str(run.get("status") or ""),
            "when": _saved_when(run.get("finished") or run.get("created")),
            "summary": _clean(run.get("summary"), 220),
            "steps": ["%s — %s" % (_clean(t.get("title"), 70),
                                   str(t.get("status") or ""))
                      for t in tasks],
            "output": outputs[0] if outputs else str(run.get("out_dir") or ""),
        })
    return out


def _job_words(row):
    steps = row.get("steps") or row.get("workers") or row.get("tasks") or []
    return {
        "title": _clean(row.get("title") or row.get("request")
                        or row.get("name") or "Job", 120),
        "status": str(row.get("status") or row.get("state") or ""),
        "when": _saved_when(row.get("when") or row.get("finished")
                            or row.get("created")),
        "summary": _clean(row.get("summary") or row.get("result")
                          or row.get("needs") or row.get("detail"), 220),
        "steps": [_clean(("%s%s — %s" % (
                      s.get("name") or s.get("title") or "Worker",
                      (" (" + str(s.get("part")) + ")") if s.get("part")
                      else "", s.get("detail") or s.get("status") or ""))
                      if isinstance(s, dict) else s, 130)
                  for s in steps][:10]
                 if isinstance(steps, (list, tuple)) else [],
        "output": str((row.get("outputs") or [None])[0]
                      or row.get("output") or row.get("output_path")
                      or row.get("output_dir") or row.get("out_dir")
                      or row.get("path") or ""),
    }


def _watching(farm, now):
    """The recorder at a glance: price, target, countdown, cost,
    feeds, and how much has been recorded. Saved facts only."""
    snap = _one(farm, "SELECT * FROM kalshi_snapshots ORDER BY ts DESC LIMIT 1")
    if not snap:
        return ""
    window = _one(farm, "SELECT * FROM kalshi_windows WHERE ticker=?",
                  (snap.get("ticker"),))
    feeds = sum(1 for k in ("coinbase", "kraken", "bitstamp")
                if snap.get(k) is not None)
    price, target = _num(snap.get("standin")), _num(window.get("target"))
    close = _num(window.get("close_ts"))
    bits = []
    if price:
        bits.append("Bitcoin $%s" % format(price, ",.0f"))
    if target:
        bits.append("target $%s (%s $%s)"
                    % (format(target, ",.0f"),
                       "above by" if price and price >= target else "below by",
                       format(abs((price or target) - target), ",.0f")))
    if close and close > now:
        mins, secs = divmod(int(close - now), 60)
        bits.append("window closes in %d:%02d" % (mins, secs))
    elif close:
        bits.append("last window closed %s" % format_time(close))
    yes, no = _num(snap.get("yes_ask")), _num(snap.get("no_ask"))
    fresh = bool(snap.get("ts") and now - snap["ts"] <= 180
                 and not (close and close <= now))
    if yes is not None:
        bits.append(("Yes %.0f¢ · No %.0f¢" if fresh else
                     "Yes was %.0f¢ · No was %.0f¢ (old)")
                    % (yes * 100, (no or 0) * 100))
    bits.append("%d/3 price sources in the last check" % feeds if fresh
                else "%d/3 sources saved then; old price, not live" % feeds)
    return ("Watching: " if fresh else "Last saved, not live: ") \
        + " · ".join(bits) + "."


def _supplement(farm, state, now):
    """Bounded extras every screen needs, whichever state source ran."""
    if not state.get("finished_trades"):
        state["finished_trades"] = [
            _trade_from_row(farm, r, now) for r in _rows(
                farm, "SELECT * FROM dynamic_picks WHERE state='settled' "
                      "ORDER BY COALESCE(outcome_ts, created) DESC LIMIT 500")]
        state["finished_trades"] += [_arb_trade(r) for r in _rows(farm,"SELECT * FROM arb_trades WHERE state!='OPEN' ORDER BY ts DESC LIMIT 500")]
        state["finished_trades"] += [_campaign_trade(r) for r in _rows(farm,"SELECT c.* FROM spot_campaigns c WHERE c.state='CLOSED' AND NOT EXISTS (SELECT 1 FROM dynamic_picks p WHERE p.lane='coins' AND p.external_id=c.id)")]
        state["finished_trades"].sort(key=lambda t:-(t.get("ts") or 0))
    if not state.get("refused"):
        state["refused"] = [
            _trade_from_row(farm, r, now) for r in _rows(
                farm, "SELECT * FROM dynamic_picks WHERE state IN "
                      "('refused','no_fill') ORDER BY id DESC LIMIT 14")]
    if not state.get("gaps"):
        state["gaps"] = _rows(farm, "SELECT * FROM arb_scans "
                                    "ORDER BY id DESC LIMIT 6")
        state["gap_trades"] = _rows(
            farm, "SELECT * FROM arb_trades ORDER BY id DESC LIMIT 10")
    if not state.get("watching"):
        state["watching"] = _watching(farm, now)
    state["approvals"], state["no_change_notes"] = _approvals(farm)
    state["jobs"] = _jobs(farm)
    try:
        coord = hive_coordinator(farm)
        state["hive"] = coord.hive()
        feed = coord.activity(7)
        if feed:
            state["activity"] = [
                _clean("%s — %s" % (a.get("when") or "", a.get("text")),
                       190) for a in feed if a.get("text")]
    except Exception:
        state.setdefault("hive", {"leads": []})
    state.setdefault("counts", {})
    for key, sql in (
            ("judged", "SELECT COUNT(*) c FROM dynamic_picks"),
            ("refused", "SELECT COUNT(*) c FROM dynamic_picks "
                        "WHERE state='refused'"),
            ("finished", "SELECT COUNT(*) c FROM dynamic_picks "
                         "WHERE state='settled'"),
            ("gap_scans", "SELECT COUNT(*) c FROM arb_scans"),
            ("gap_trades", "SELECT COUNT(*) c FROM arb_trades"),
            ("jobs", "SELECT COUNT(*) c FROM runs")):
        state["counts"].setdefault(key, _one(farm, sql).get("c", 0))
    if state.get("in_trades") is None:
        state["in_trades"] = round(float(state.get("working") or 0)
                                   - float(state.get("waiting") or 0), 2)
    state.setdefault("waiting", 0.0)
    try:
        state["visual"] = load_visual(farm, now=now,
                                      stopped=bool(state.get("stopped")))
    except Exception:
        state["visual"] = {}
    try:
        state["live_work"] = load_live_work(farm, now=now)
    except Exception:
        state["live_work"] = {}
    try:
        state["learning_view"] = load_learning(farm, now=now)
    except Exception:
        state["learning_view"] = {}
    # Every trade carries its own platform's accuracy standing, so a
    # chance number is never shown without its track record.
    cards = {c.get("lane"): c for c in
             (state.get("learning_view") or {}).get("accuracy_cards") or []}
    for group in ("open_trades", "finished_trades", "refused_trades"):
        for t in state.get(group) or []:
            lane = t.get("lane")
            if lane == "gaps":
                t["accuracy_line"] = ("Price gaps: no prediction model — "
                                      "both sides are bought together.")
            elif lane in cards:
                t["accuracy_line"] = "%s model standing: %s" % (
                    cards[lane].get("label") or t.get("lane_label") or lane,
                    cards[lane].get("verdict") or "not proven yet")
            else:
                t["accuracy_line"] = ""
    return state


def _fallback_state(farm, now):
    started = _num(farm.get_setting("dyn_allowance", ""))
    stopped = farm.get_setting("farm_stopped") == "1"
    recording = farm.get_setting("trading_recording") == "1"
    lanes = _lane_rows(farm, now)
    open_rows = _rows(farm, "SELECT * FROM dynamic_picks WHERE state IN "
                            "('open','pending') ORDER BY id")
    trades = [_trade_from_row(farm, r, now) for r in open_rows]
    m=_unified_cached(farm,now)
    if m:
        trades=[]
        for p in m.get("positions") or []:
            if p.get("kind")=="arb": trades.append(_arb_trade(p["row"],p))
            elif p.get("kind")=="campaign" and not p.get("row"): trades.append(_campaign_trade(p["campaign"],p))
            elif p.get("row"): trades.append(_trade_from_row(farm,p["row"],now))
        finished=m["finished_result"]; vault=m["vault"]; working=m["working"]
        cash=m["cash"]; worth=m["worth"]; started=m["started"]
    else:
        finished=vault=working=0.0; cash=worth=None
    newest = max([l["last_ts"] for l in lanes if l.get("last_ts")],
                 default=None)
    if stopped:
        running, running_text = False, (
            "Emergency Stop is on — no new trades or work. "
            "Trades already open stay watched and sell by their own plan.")
    elif started is None:
        running, running_text = False, "Not started yet."
    elif newest and now - newest < 15 * 60:  # any lane, not Kalshi alone
        running, running_text = True, (
            "Running — last check %s ago. Fake money only."
            % age_text(now - newest))
    elif recording:
        running, running_text = False, (
            "Turned on, but the last saved check was %s ago. "
            "Fake money only." % age_text(now - newest) if newest else
            "Turned on — the first check is running. Fake money only.")
    else:
        running, running_text = False, "Not running — price checking is off."
    activity = []
    for lane in sorted(lanes, key=lambda l: -(l.get("last_ts") or 0)):
        if lane.get("last_ts"):
            activity.append("%s · %s ago — %s" % (
                lane["label"], age_text(now - lane["last_ts"]),
                lane["line"]))
    for trade in trades:
        activity.append("Watching %s (%s), %s in."
                        % (trade["label"], trade["lane_label"],
                           _money(trade["cost"])))
    learning = _one(farm, "SELECT COUNT(*) c FROM learning_adjustments WHERE status='active' AND (COALESCE(extra_edge,0)<>0 OR COALESCE(size_factor,1)<>1 OR kind LIKE '%bench%')")
    changes = int(learning.get("c") or 0)
    vs = vault_status(farm)
    return {
        "source": "direct queries (home_state not present)",
        "vault_sweeps_on": vs["sweeps_on"],
        "vault_chosen": vs["chosen"],
        "vault_pct_origin": vs["pct_origin"],
        "setup": started is not None, "running": running,
        "running_text": running_text, "stopped": stopped,
        "last_check_ts": newest,
        "lanes": lanes, "started": started, "worth": worth, "cash": cash,
        "working": working, "vault": vault,
        "waiting": (m or {}).get("waiting",0.0), "in_trades": (m or {}).get("in_trades"),
        "bought": (m or {}).get("bought",0.0), "committed": (m or {}).get("committed",0.0),
        "fees": (m or {}).get("fees",0.0), "equation": (m or {}).get("equation"),
        "cross_check": (m or {}).get("cross_check"), "partial_result": (m or {}).get("partial_result"),
        "reconciliation_problem": (m or {}).get("reconciliation_problem") or "",
        "valuation_problems": (m or {}).get("valuation_problems") or [],
        "valuation_complete": (m or {}).get("valuation_complete",True),
        "prices_stale": (m or {}).get("prices_stale",False),
        "price_age_seconds": (m or {}).get("price_age_seconds"),
        "closed_waiting_count": (m or {}).get("closed_waiting_count",0),
        "finished": finished, "open_trades": trades,
        "activity": activity[:7],
        "hive_now": ("Checking Kalshi, coins, Polymarket and price gaps "
                     "every minute, and grading everything it refuses."
                     if recording and not stopped else running_text),
        "learning": ("Learning has changed %s so far."
                     % plural(changes, "setting") if changes else
                     "Learning has not changed a setting yet — every "
                     "trade and refusal is recorded and graded."),
        "counts": {},
    }


def _pick(data, *keys):
    pools = [data] + [data[k] for k in ("money", "status", "account",
                                        "headline", "summary")
                      if isinstance(data.get(k), dict)]
    for pool in pools:
        for key in keys:
            if pool.get(key) is not None:
                return pool[key]
    return None


def _normalise_trade(farm, item, now):
    if not isinstance(item, dict):
        return {"label": _clean(item, 90), "lane": "kalshi",
                "lane_label": "Kalshi", "cost": 0.0, "worth": None,
                "worth_note": "", "side": "", "state": "open", "pnl": None,
                "ts": None, "why": "", "plan": "", "detail": ""}
    if item.get("symbol") and not (item.get("label") or item.get("name")):
        base = _trade_from_row(farm, item, now)
    else:
        lane = _lane_key(item.get("raw_lane") or item.get("lane") or item.get("lane_label"))
        base = {
            "id": item.get("id"), "lane": lane,
            "lane_label": LANE_LABELS[lane],
            "label": _clean(item.get("label") or item.get("name")
                            or item.get("title") or "Trade", 110),
            "side": str(item.get("side") or "").title(),
            "state": ("pending" if str(item.get("state_plain") or "")
                      .startswith("Waiting") else
                      str(item.get("state") or item.get("status")
                          or "open")),
            "cost": _num(item.get("committed"), item.get("cost"),
                         item.get("dollars"), item.get("bought"),
                         item.get("working"), item.get("put_in"),
                         item.get("amount")) or 0.0,
            "worth": _num(item.get("worth"), item.get("value"),
                          item.get("worth_now")),
            "worth_note": _clean(item.get("worth_note"), 70),
            "pnl": _num(item.get("pnl"), item.get("result")),
            "ts": _num(item.get("ts"), item.get("created"),
                       item.get("outcome_ts")),
            "why": "", "plan": "", "detail": "",
        }
    why = item.get("why") or item.get("why_picked") or item.get("reason_plain")
    plan = (item.get("plan") if isinstance(item.get("plan"), str)
            else item.get("plan_plain") or item.get("plan_text"))
    if why:
        base["why"] = _clean(why, 220)
    if plan:
        base["plan"] = _clean(plan, 700)
    detail = (item.get("ends_plain") or item.get("detail")
              or item.get("line") or item.get("summary"))
    if detail:
        base["detail"] = _clean(detail, 220)
    for key in ("waiting", "in_value", "bought", "ends", "filled",
                "remaining", "avg_price", "fees", "got_back",
                "got_back_derived", "price_known", "raw_lane", "kind",
                "symbol", "campaign_id", "sell_now", "price_ts",
                "price_source", "price_age_seconds", "stale", "executable",
                "valuation_state", "valuation_note", "quantity", "sellable",
                "unsellable", "exit_fees", "best_bid", "close_ts"):
        if item.get(key) is not None:
            base[key] = item[key]
    if item.get("side"):
        base["side"] = str(item["side"]).title()
    base.setdefault("waiting", 0.0)
    base.setdefault("ends", None)
    # Chance/why/contract fields come from the pick's own saved row,
    # so the normalised state carries exactly what the record holds.
    if item.get("id") and item.get("kind") in (None, "pick"):
        rows = _rows(farm, "SELECT * FROM dynamic_picks WHERE id=?",
                     (item["id"],))
        if rows:
            row = rows[0]
            base.update(_chance_fields(row))
            if base["contract_line"] and base.get("worth") is not None:
                base["contract_line"] += (
                    " Worth now %s at the best real buyer — selling "
                    "now pays about that, exit fee already out."
                    % _money(base["worth"]))
            if not base.get("why"):
                base["why"] = _why_words(row)
            if not base.get("plan"):
                base["plan"] = _plan_words(row)
    return base


def _normalise_home_state(farm, data, now):
    lanes_raw = _pick(data, "lanes") or []
    if isinstance(lanes_raw, dict):
        lanes_raw = [dict(v, key=k) if isinstance(v, dict)
                     else {"key": k, "line": str(v)}
                     for k, v in lanes_raw.items()]
    # home_state has 8 honest lanes; the screen groups Kalshi's
    # lengths into one line (newest check wins) and keeps history /
    # watcher in details, never as extra front-door clutter.
    grouped = {}
    for item in lanes_raw:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("key") or "")
        if raw in ("kalshi-history", "watcher"):
            continue
        key = _lane_key(raw or item.get("lane") or item.get("name"))
        ts = _num(item.get("last_check"), item.get("last_ts"),
                  item.get("checked_ts"), item.get("ts"))
        if key in grouped and (grouped[key].get("last_ts") or 0) >= (ts or 0):
            continue
        status = str(item.get("status") or item.get("state") or "")
        grouped[key] = {
            "key": key, "label": LANE_LABELS[key],
            "ok": bool(item.get("fresh", item.get("ok", False))),
            "last_ts": ts,
            "when": str(item.get("when") or
                        ("%s ago" % age_text(now - ts) if ts else "")),
            "line": _clean(" ".join(x for x in (
                status + "." if status else "",
                str(item.get("detail_plain") or item.get("detail")
                    or item.get("line") or "")) if x), 160) or "checked",
            "status": "error" if status == "Problem" else status}
    lanes = list(grouped.values())
    seen = {l["key"] for l in lanes}
    lanes += [l for l in _lane_rows(farm, now) if l["key"] not in seen]
    lanes.sort(key=lambda l: list(LANE_LABELS).index(l["key"]))
    running_raw = _pick(data, "running")
    stopped = bool(_pick(data, "emergency_stop", "stopped", "stop"))
    if isinstance(running_raw, dict):
        running = bool(running_raw.get("on", running_raw.get("running")))
        running_text = _clean(running_raw.get("text")
                              or running_raw.get("line"), 200)
    else:
        running = bool(running_raw)
        running_text = _clean(_pick(data, "running_plain",
                                    "running_text", "status_text",
                                    "headline_text"), 240)
    if not running_text:
        running_text = ("Emergency Stop is on — no new trades or work. "
                        "Trades already open stay watched." if stopped
                        else "Running. Fake money only." if running
                        else "Not running.")
    activity_raw = _pick(data, "recent_activity", "activity") or []
    activity = []
    for item in activity_raw:
        if isinstance(item, dict):
            ts = _num(item.get("ts"), item.get("time"), item.get("created"))
            line = _clean(item.get("text") or item.get("line")
                          or item.get("detail") or item.get("title"), 170)
            if ts and line:
                line = "%s ago — %s" % (age_text(now - ts), line)
        else:
            line = _clean(item, 180)
        if line:
            activity.append(line)
    hive = _pick(data, "hive_now", "hive", "doing_now") or ""
    if isinstance(hive, dict):
        hive = hive.get("text") or hive.get("line") or " · ".join(
            _clean(v, 80) for v in hive.values() if isinstance(v, str))
    elif isinstance(hive, (list, tuple)):
        hive = " · ".join(_clean(x.get("text") or x.get("line") or x, 90)
                          if isinstance(x, dict) else _clean(x, 90)
                          for x in hive)
    started = _num(_pick(data, "started", "allowance", "start"))
    counts = dict(_pick(data, "counts") or {})
    counts.setdefault("finished", counts.get("finished_trades", 0))
    counts.setdefault("refused", counts.get("passed_on", 0))
    counts.setdefault("gap_scans", counts.get("price_gap_checks", 0))
    eyes = data.get("eyes") or {}
    watching = ""
    if eyes.get("bitcoin_price") is not None:
        bits = ["Bitcoin $%s" % format(eyes["bitcoin_price"], ",.0f")]
        if eyes.get("target") is not None:
            bits.append("target $%s (%s $%s)" % (
                format(eyes["target"], ",.0f"),
                "above by" if (eyes.get("distance") or 0) >= 0
                else "below by",
                format(abs(eyes.get("distance") or 0), ",.0f")))
        if eyes.get("countdown_seconds"):
            m_, s_ = divmod(int(eyes["countdown_seconds"]), 60)
            bits.append("window closes in %d:%02d" % (m_, s_))
        if eyes.get("yes_cost_cents") is not None:
            bits.append(("Yes %.0f¢ · No %.0f¢" if eyes.get("fresh")
                         else "Yes was %.0f¢ · No was %.0f¢ (old)") % (
                eyes["yes_cost_cents"], eyes.get("no_cost_cents") or 0))
        if eyes.get("fresh"):
            bits.append("%d/%d price sources in the last check"
                        % (eyes.get("feeds_live") or 0,
                           eyes.get("feeds_total") or 3))
        else:
            bits.append("%d/%d sources saved then; old price, not live"
                        % (eyes.get("feeds_saved") or 0,
                           eyes.get("feeds_total") or 3))
        watching = ("Watching: " if eyes.get("fresh")
                    else "Last saved, not live: ") \
            + " · ".join(bits) + "."
        if eyes.get("up_pct_plain") and eyes.get("settled_windows"):
            watching += " " + eyes["up_pct_plain"]
    return {
        "source": "home_state.get_home_state",
        "setup": bool(data.get("started_test")
                      if data.get("started_test") is not None
                      else started is not None),
        "running": running and not stopped, "running_text": running_text,
        "last_check_ts": _num(data.get("last_check_ts")),
        "stopped": stopped, "lanes": lanes, "started": started,
        "worth": _num(_pick(data, "worth", "worth_now", "value")),
        "cash": _num(_pick(data, "cash", "free_cash", "free")),
        "working": _num(_pick(data, "working", "in_trades", "deployed"))
                   or 0.0,
        "vault": _num(_pick(data, "vault", "set_aside")) or 0.0,
        "finished": _num(_pick(data, "finished_result", "finished",
                               "pnl")) or 0.0,
        "open_trades": [_normalise_trade(farm, t, now)
                        for t in (_pick(data, "open_trades", "open")
                                  or [])],
        "finished_trades": [_normalise_trade(farm, t, now)
                            for t in (_pick(data, "finished_trades")
                                      or [])],
        "activity": activity[:7], "hive_now": _clean(hive, 240),
        "learning": _clean(_pick(data, "learning_plain", "learning"), 240),
        "counts": counts, "watching": watching,
        "eyes": eyes, "errors": data.get("errors") or [],
        "committed": _num(data.get("committed")) or 0.0,
        "waiting": _num(data.get("waiting")) or 0.0,
        "in_trades": _num(data.get("in_trades")),
        "bought": _num(data.get("bought")) or 0.0,
        "fees": _num(data.get("fees")) or 0.0,
        "needs_you": data.get("needs_you") or "",
        "equation": data.get("equation"), "cross_check": data.get("cross_check"),
        "partial_result": data.get("partial_result"),
        "reconciliation_mismatch": data.get("reconciliation_mismatch"),
        "reconciliation_problem": data.get("reconciliation_problem") or "",
        "valuation_problems": data.get("valuation_problems") or [],
        "valuation_complete": data.get("valuation_complete", True),
        "prices_stale": data.get("prices_stale", False),
        "price_age_seconds": data.get("price_age_seconds"),
        "closed_waiting_count": data.get("closed_waiting_count",0),
        "open_result": data.get("open_result"),
        "finished_summary": data.get("finished_summary") or {},
        # Carried through, never dropped: _refresh_home hands
        # these to the money bar, and a state built without them
        # once made Home print "sweeps are off" while sweeps
        # were on (the same dropped-key defect, one level up).
        "vault_sweeps_on": bool(data.get("vault_sweeps_on")),
        "vault_chosen": bool(data.get("vault_chosen")),
        "vault_pct_origin": ("joshua" if data.get("vault_pct_origin")
                             == "joshua" else "default"),
    }


def load_state(farm, now=None):
    """One state shape for every screen; never raises at the window.

    The real read is home_state.get_home_state. The bounded direct
    queries are an emergency fallback only, labelled in details.
    """
    now = time.time() if now is None else now
    state, problem = None, ""
    try:
        # Upgrade path: an account started before the set-aside
        # percent was part of setup gets Joshua's 75% applied
        # automatically here -- never a prompt, never a choice.
        ensure_vault_pct(farm)
    except Exception:
        pass
    try:
        data = get_home_state(farm, now=now)
        if isinstance(data, dict) and data:
            state = _normalise_home_state(farm, data, now)
    except Exception as exc:
        problem = "home_state failed: %s" % exc
    if state is None:
        state = _fallback_state(farm, now)
        if problem:
            state["source"] += " (%s)" % problem
    state = _supplement(farm, state, now)
    state["snapshot_ts"] = now
    return state


def data_dir():
    return default_data_dir()


def setup_log(folder):
    folder.mkdir(parents=True, exist_ok=True)
    # encoding spelled out: the Windows default (cp1252) cannot
    # write every character a market name or traceback can carry,
    # and a log line that fails to write is a lost error.
    handler = RotatingFileHandler(folder / "agent-farm.log",
                                  maxBytes=500000, backupCount=3,
                                  encoding="utf-8", errors="replace")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s"))
    log = logging.getLogger("agent_farm")
    log.setLevel(logging.INFO)
    if not log.handlers:
        log.addHandler(handler)
    sys.excepthook = lambda *a: log.error(
        "".join(traceback.format_exception(*a)))
    return log


class ChatInput(QPlainTextEdit):
    submitted = Signal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) \
                and not event.modifiers() & Qt.ShiftModifier:
            self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _WorkThread(QThread):
    done = Signal(object)

    def __init__(self, window, fn):
        super().__init__(window)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn())
        except Exception as exc:
            self.done.emit({"error": str(exc)})



class Window(QMainWindow):
    # Phone controls arrive on the deck's server thread and run
    # here, on the window's own thread, like a click.
    _phone_action_signal = Signal(object)

    def __init__(self, farm=None):
        super().__init__()
        self.farm = farm or Farm(data_dir())
        self.data = Path(getattr(self.farm, "data_dir", data_dir()))
        self.log = setup_log(self.data)
        self.state = {}
        self._real_theme = False
        self.screen_name = "Home"
        self.lane_filter = "all"
        self.refresh_timings = {}
        self._state_thread = None
        self._reset_thread = None
        self.trade_thread = None
        self.job_thread = None
        self.swarm_thread = None
        self._poll_missed = False
        self._watcher_text = ""
        self.last_refresh_ts = None
        self.next_refresh_ts = None
        # Off until the Phone button turns it on. The deck holds no
        # farm: _apply_state pushes it the exact screen just painted,
        # and its four controls come back through the signal above.
        self.phone_deck = PhoneDeck(controls={
            "refresh": lambda: self._phone_control("refresh"),
            "ask": lambda text: self._phone_control("ask", text),
            "stop": lambda: self._phone_control("stop"),
            "resume": lambda: self._phone_control("resume")})
        self._phone_dialog_box = None
        self._phone_action_signal.connect(self._run_phone_action)
        self.setWindowTitle(APP_TITLE)
        self.resize(1366, 768)
        settings = QSettings("BrokeNBored", "AgentFarm")
        geo = settings.value("geometry")
        if geo:
            self.restoreGeometry(geo)
        self.setMinimumSize(0, 0)
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(min(self.width(), available.width()),
                        min(self.height(), available.height()))

        centre = QWidget()
        centre.setMinimumSize(0, 0)
        column = QVBoxLayout(centre)
        column.setContentsMargins(16, 10, 16, 12)
        column.setSpacing(9)
        column.addLayout(self._top_bar())
        self.real_banner = None
        if IS_WINDOWS:
            self.real_banner = QLabel("")
            self.real_banner.setObjectName("realBanner")
            self.real_banner.setVisible(False)
            column.addWidget(self.real_banner)
        self.stack = QStackedWidget()
        self.stack.setMinimumSize(0, 0)
        self.pages = {"Home": self._home_page(),
                      "Trades": self._trades_page(),
                      "Accounts": self._accounts_page(),
                      "Learning": self._learning_page(),
                      "Work": self._work_page(),
                      "Settings": self._settings_page()}
        for name in SCREENS:
            self.pages[name].setMinimumSize(0, 0)
            self.pages[name].setSizePolicy(QSizePolicy.Expanding,
                                           QSizePolicy.Ignored)
            self.stack.addWidget(self.pages[name])
        column.addWidget(self.stack, 1)
        self.setCentralWidget(centre)

        self.trade_timer = QTimer(self)
        self.trade_timer.timeout.connect(self._poll_trading)
        self.open_timer = QTimer(self)
        self.open_timer.timeout.connect(self._poll_open_trades)
        self.open_timer.start(20 * 1000)
        self.swarm_timer = QTimer(self)
        self.swarm_timer.timeout.connect(self._run_swarm_background)
        self.swarm_timer.start(60 * 60 * 1000)
        self.swarm_first_timer = QTimer(self)
        self.swarm_first_timer.setSingleShot(True)
        self.swarm_first_timer.timeout.connect(self._run_swarm_background)
        self.swarm_first_timer.start(5 * 60 * 1000)
        # The window re-reads saved state off its own thread, so a
        # watcher check landing in the database shows up here without
        # the screen ever freezing on a query.
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self._refresh_in_background)
        self.refresh_timer.start(AUTO_REFRESH_SECONDS * 1000)
        self.phone_timer = QTimer(self)
        self.phone_timer.timeout.connect(self._refresh_phone_line)
        self.phone_timer.start(2000)

        self.refresh_all()
        if IS_WINDOWS:
            self._sync_real_mode_ui()
        self._sync_recording()
        if self.trade_timer.isActive() \
                and self.farm.get_setting("trading_recording") == "1":
            self._poll_trading()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.drawPixmap(0, 0, backdrop(
            self.width(), self.height(),
            real=getattr(self, "_real_theme", False)))
        painter.end()

    # -- chrome: name, four screens, one stop button ---------------------

    def _top_bar(self):
        row = QHBoxLayout()
        row.setSpacing(8)
        wordmark = QLabel("DUBHUB")
        wordmark.setObjectName("wordmark")
        row.addWidget(wordmark)
        self.top_note = QLabel("fake money only")
        self.top_note.setObjectName("hint")
        row.addWidget(self.top_note)
        self.mode_switch = None
        if IS_WINDOWS:
            # THE real-money control: one switch at the top of the
            # app. Paper is the normal theme; Real shifts the whole
            # app's color and turns real orders on. One click each
            # way -- the same kind of control the paper lanes use.
            mode_label = QLabel("Money:")
            mode_label.setObjectName("hint")
            row.addWidget(mode_label)
            self.mode_switch = QPushButton("PAPER")
            self.mode_switch.setObjectName("modeSwitch")
            self.mode_switch.setCheckable(True)
            self.mode_switch.setToolTip(
                "Paper money or real money, for the whole app. "
                "Flip to REAL MONEY and the whole app changes "
                "color; real orders can then be placed. Flip back "
                "and everything is paper again.")
            self.mode_switch.toggled.connect(self._on_mode_switch)
            row.addWidget(self.mode_switch)
        row.addStretch(1)
        self.nav_buttons = {}
        for name in SCREENS:
            button = QPushButton(name)
            button.setObjectName("nav")
            button.setCheckable(True)
            button.clicked.connect(
                lambda _=False, n=name: self.show_screen(n))
            self.nav_buttons[name] = button
            row.addWidget(button)
        row.addStretch(1)
        self.phone_btn = QPushButton("Phone")
        self.phone_btn.setToolTip(
            "See DUBHUB on your phone over the home network. Off "
            "until you turn it on; one new link every time.")
        self.phone_btn.clicked.connect(self._phone_dialog)
        row.addWidget(self.phone_btn)
        self.stop_btn = QPushButton("Emergency Stop")
        self.stop_btn.setObjectName("stopButton")
        self.stop_btn.setToolTip(
            "Stops new trades and new work. Trades already open stay "
            "watched and sell by their own plan — nothing is dumped.")
        self.stop_btn.clicked.connect(self._stop_button)
        row.addWidget(self.stop_btn)
        return row

    def show_screen(self, name):
        if name not in self.pages:
            return False
        self.screen_name = name
        if hasattr(self, "chat_result"):
            self.chat_result.setText("")
        self.stack.setCurrentWidget(self.pages[name])
        for key, button in self.nav_buttons.items():
            button.setChecked(key == name)
        self.refresh_all()
        if name == "Settings":
            self._refresh_model_card()
        return True

    # Old callers and tests spoke in tabs; the screens are the same idea.
    def _show_tab(self, name):
        aliases = {"Start Here": "Home", "Main Chat": "Home",
                   "Trading Base": "Trades", "Polymarket": "Trades",
                   "Creep Board": "Work", "Money Board": "Home",
                   "Approvals": "Work", "Search": "Home",
                   "Settings": "Settings"}
        return self.show_screen(aliases.get(name, name))

    def _say(self, title, body):
        QMessageBox.information(self, title, body)

    # -- Home -------------------------------------------------------------

    def _home_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)
        self.first_run = self._first_run_panel()
        lay.addWidget(self.first_run, 1)
        self.home_body = QWidget()
        body = QVBoxLayout(self.home_body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(7)

        status_frame, status_lay = _card("next", (16, 8, 12, 8))
        status_row = QHBoxLayout(); status_row.setSpacing(10)
        self.home_status = _text("", "plainText")
        self.home_status.setStyleSheet("font-size:19px;font-weight:bold;")
        status_row.addWidget(self.home_status, 1)
        self.refresh_btn = QPushButton("↻ Refresh now")
        self.refresh_btn.setObjectName("send")
        self.refresh_btn.setFixedSize(150, 42)
        self.refresh_btn.setToolTip("Re-reads saved data now. No market request.")
        self.refresh_btn.clicked.connect(self._refresh_now)
        status_row.addWidget(self.refresh_btn)
        status_lay.addLayout(status_row)
        body.addWidget(status_frame)

        money_row = QHBoxLayout(); money_row.setSpacing(7)
        self.money_bar = MoneyBar(); self.money_bar.setFixedHeight(238)
        self.money_bar.picked.connect(lambda d: self._home_detail(d["title"], d["body"]))
        money_row.addWidget(self.money_bar, 3)
        self.open_panel = OpenTradePanel(); self.open_panel.setFixedHeight(238)
        self.open_panel.picked.connect(self._trade_clicked_home)
        money_row.addWidget(self.open_panel, 2)
        body.addLayout(money_row)

        middle = QHBoxLayout(); middle.setSpacing(7)
        frame, inner = _card(); inner.addWidget(_text("History — your trades", "cardTitle"))
        self.home_happened = _text("", "plainText"); inner.addWidget(self.home_happened, 1)
        middle.addWidget(frame, 4)
        frame, inner = _card(); inner.addWidget(_text("Learning — set by DUBHUB", "cardTitle"))
        self.home_learning = _text("", "plainText"); inner.addWidget(self.home_learning, 1)
        learn_btn = QPushButton("See what it changed")
        learn_btn.clicked.connect(lambda: self.show_screen("Learning"))
        inner.addWidget(learn_btn); middle.addWidget(frame, 4)
        frame, inner = _card(); inner.addWidget(_text("Lanes", "cardTitle"))
        self.home_lanes = _text("", "plainText"); inner.addWidget(self.home_lanes, 1)
        middle.addWidget(frame, 3)
        body.addLayout(middle, 1)

        chat_frame, chat_lay = _card("next", (14, 7, 14, 8))
        chat_lay.setSpacing(4)
        head = QHBoxLayout()
        chat_title = QLabel("Coordinator")
        chat_title.setObjectName("cardTitle")
        head.addWidget(chat_title)
        self.status_label = _text("", "hint")
        head.addWidget(self.status_label, 1)
        self.needs_btn = QPushButton("")
        self.needs_btn.setObjectName("needsButton")
        self.needs_btn.clicked.connect(lambda: self.show_screen("Work"))
        self.needs_btn.hide()
        head.addWidget(self.needs_btn)
        chat_lay.addLayout(head)
        chat_lay.addWidget(_text(
            "Type a question to get a saved-data answer, or a job "
            "for the coordinator to do. Questions never trade.", "hint"))
        self.chat_result = _text("", "chatResult")
        self.chat_result.setMinimumHeight(28)
        self.chat_result.setMaximumHeight(64)
        chat_lay.addWidget(self.chat_result)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.input = ChatInput()
        self.input.setPlaceholderText("Type here, then press Enter…")
        self.input.setFixedHeight(38)
        self.input.submitted.connect(self.send)
        row.addWidget(self.input, 1)
        self.send_btn = QPushButton("Send")
        self.send_btn.setObjectName("send")
        self.send_btn.clicked.connect(self.send)
        row.addWidget(self.send_btn)
        caps = QPushButton("What can it do?")
        caps.clicked.connect(self._show_capabilities)
        row.addWidget(caps)
        chat_lay.addLayout(row)
        body.addWidget(chat_frame)
        lay.addWidget(self.home_body, 1)
        return page

    def _show_capabilities(self):
        self._say("What DUBHUB can do",
                  "Answer questions from saved trading data.\n"
                  "Summarise or search a folder you pick.\n"
                  "Organise copies, find duplicates, or make a clean pack.\n"
                  "Make a document or checklist from your words.\n"
                  "Make a trading report.\n\n"
                  "Trading settings are automatic. You do not need to tune them.")

    def _home_detail(self, title, body):
        self.chat_result.setText("%s — %s" % (title, body))

    def _lead_clicked(self, lead):
        counts = lead.get("counts") or {}
        now = time.time()
        if lead.get("paused_until"):
            when = "resumes itself at " + format_time(lead["paused_until"])
        elif lead.get("next_due"):
            nxt = lead["next_due"]
            when = ("next check due now" if nxt <= now else
                    "next check in about %ds" % int(nxt - now))
        else:
            when = "no next check saved"
        state = {"alive": "working", "paused": "paused",
                 "problem": "broken", "stale": "behind",
                 "stopped": "stopped", "waiting": "waiting"}.get(
                     lead.get("state"), lead.get("state") or "")
        work = ""
        if lead["key"] in ("kalshi", "coins", "polymarket", "gaps"):
            work = (" %s checked · %s passed on · %s could not "
                    "buy · %s finished." % (
                        format(int(counts.get("judged") or 0), ","),
                        format(int(counts.get("refused") or 0), ","),
                        int(counts.get("no_fill") or 0),
                        counts.get("finished") or 0))
        self._home_detail(
            "%s — %s" % (lead["name"], state),
            "%s. Checked %s, %s.%s" % (
                lead.get("doing") or lead.get("what") or "",
                visual_ago(lead.get("last_check")), when, work))

    def _window_clicked(self, row):
        if isinstance(row, dict) and row.get("trade"):
            self._trade_clicked_home(row["trade"])
            return
        up = row.get("result") == "yes"
        self._home_detail(
            "Bitcoin window, %s" % format_time(row.get("close_ts"),
                                               with_date=True),
            "Finished %s. Target %s%s. This is the record, not a "
            "prediction." % (
                "UP" if up else "DOWN", _money(row.get("target")),
                ", ended at %s" % _money(row.get("expiration_value"))
                if row.get("expiration_value") else ""))

    def _trade_clicked_home(self, trade):
        self.show_screen("Trades")
        self._show_trade_detail(trade)

    def _first_run_panel(self):
        panel = GlassPanel(warm=True)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(70, 34, 70, 40)
        lay.setSpacing(12)
        lay.addStretch(1)
        hive = HiveView(compact=True)
        hive.setFixedHeight(130)
        hive.set_data([{"name": n, "running": 0, "done": 0, "drones": 0}
                       for n in ("Kalshi", "Coins", "Polymarket",
                                 "Price gaps", "Work")])
        lay.addWidget(hive)
        title = QLabel("DUBHUB")
        title.setObjectName("plainBig")
        title.setAlignment(Qt.AlignCenter)
        lay.addWidget(title)
        words = _text(
            "One coordinator with a hive under it. It checks Kalshi, "
            "coins, Polymarket and price gaps by itself, trades with "
            "fake money only, records and grades everything, and does "
            "file work you give it.\n\n"
            "No real money. No account. No keys.\n\n"
            "Pick how much fake money to start with. Nothing is "
            "picked until you click, and that one click starts "
            "everything.",
            "plainText")
        words.setAlignment(Qt.AlignCenter)
        lay.addWidget(words)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addStretch()
        self.first_run_buttons = {}
        for amount in (Farm.FRESH_START_AMOUNT, 100, 500):
            button = QPushButton("Start with $%s" % format(amount, ","))
            button.setObjectName("send")
            button.clicked.connect(
                lambda _=False, a=amount: self._start_fake_money(a))
            self.first_run_buttons[amount] = button
            row.addWidget(button)
        row.addStretch()
        lay.addLayout(row)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch()
        self.first_amount = QLineEdit()
        self.first_amount.setPlaceholderText("Different amount, example 250")
        self.first_amount.setMaximumWidth(240)
        self.first_amount.returnPressed.connect(
            lambda: self._start_fake_money())
        row.addWidget(self.first_amount)
        custom = QPushButton("Start with this amount")
        custom.clicked.connect(lambda: self._start_fake_money())
        row.addWidget(custom)
        restore = QPushButton("Restore a backup instead")
        restore.clicked.connect(lambda: self._restore())
        row.addWidget(restore)
        row.addStretch()
        lay.addLayout(row)
        aside = _text(
            "Set-aside: 75% of every win's profit goes into the "
            "set-aside, where losses can never touch it. Joshua "
            "set that percent on his Linux PC, and it is set "
            "automatically when this account starts -- the same "
            "on Windows, the same everywhere. Change it any time "
            "later by telling DUBHUB.",
            "guide")
        aside.setAlignment(Qt.AlignCenter)
        lay.addWidget(aside)
        self.first_run_error = _text("", "guide")
        self.first_run_error.setAlignment(Qt.AlignCenter)
        self.first_run_error.hide()
        lay.addWidget(self.first_run_error)
        lay.addStretch(2)
        return panel

    def _refresh_home(self):
        state = self.state
        setup = bool(state.get("setup"))
        self.first_run.setVisible(not setup)
        self.home_body.setVisible(setup)
        if not setup:
            return
        try:
            ensure_vault_pct(self.farm)
        except Exception:
            pass
        visual = state.get("visual") or {}
        leads = visual.get("leads") or []
        problems = [l for l in leads if l.get("state") == "problem"]
        running = ((state.get("live_work") or {}).get("view") or {}).get("running") or []
        checked = [l for l in leads if l.get("last_check")]
        newest = max(checked, key=lambda l: l["last_check"], default=None)
        if state.get("stopped"):
            status = "Emergency Stop is on — no new trades; open trades stay watched."
        elif problems:
            status = "Problem with %s; the other lanes keep checking." % ", ".join(l["name"] for l in problems)
        elif running:
            status = "Working now: %s." % str(
                running[0].get("job", "a saved job")).rstrip(".")
        elif newest:
            behind = newest.get("state") == "stale" or time.time() - newest["last_check"] > 900
            status = ("%s — last real check %s (%s)." % ("Behind" if behind else "Running between checks", visual_ago(newest["last_check"]), newest["name"]))
        else:
            status = "Turned on — no real check saved yet."
        self.home_status.setText(status)
        self.status_label.setText("")
        data = {k: state.get(k) for k in _HOME_MONEY_KEYS}
        data["valuation_complete"] = state.get("valuation_complete", True)
        data["closed_waiting_count"] = state.get("closed_waiting_count", 0)
        self.money_bar.set_data(data)
        trades = state.get("open_trades") or []
        note = ""
        if not trades:
            c = ((visual.get("lane_counts") or {}).get("all") or {})
            note = ("Lifetime possible-trade checks: %s passed on, %s could not buy, %s finished. Same market can be checked more than once."
                    % (format(int(c.get("refused") or 0), ","), int(c.get("no_fill") or 0),
                       (state.get("counts") or {}).get("finished") or 0))
        self.open_panel.set_data(trades, note)
        due = [l for l in leads if l.get("next_due")]
        nxt = min(due, key=lambda l: l["next_due"], default=None)
        now = time.time()
        next_words = "not saved"
        if nxt:
            next_words = ("due now (%s)" % nxt["name"] if nxt["next_due"] <= now
                          else "in about %s (%s)" % (age_text(nxt["next_due"] - now), nxt["name"]))
        finished = state.get("finished_trades") or []
        hist = []
        for t in finished[:5]:
            lab = (t.get("label") or "Trade")[:46]
            if t.get("side"):
                lab += " — " + t["side"]
            hist.append("%s\n  in %s · back %s · %s · %s" % (
                lab, _money(t.get("cost")), _money(t.get("got_back")),
                _signed(t.get("pnl")),
                format_time(t.get("ts"), with_date=True)))
        self.home_happened.setText(
            "Last check: %s%s\nNext check: %s\n\nHISTORY — newest first\n%s"
            % (visual_ago(newest["last_check"]) if newest else "never",
               " · " + newest["name"] if newest else "", next_words,
               "\n".join(hist) if hist else "No finished trades yet."))
        learn = state.get("learning_view") or {}
        cards = learn.get("cards") or []
        self.home_learning.setText(
            ("No settings for you to tune.\n%s: %s" % (cards[0]["name"], cards[0]["changed"]))
            if cards else "No settings for you to tune. No learning review saved yet.")
        words = {"alive": "checked", "paused": "paused", "problem": "problem",
                 "stale": "behind", "stopped": "stopped", "waiting": "waiting"}
        self.home_lanes.setText("\n".join(
            "%s — %s%s" % (l["name"], words.get(l.get("state"), l.get("state") or ""),
                           ", " + visual_ago(l["last_check"]) if l.get("last_check") else "")
            for l in leads if l.get("key") in ("kalshi", "coins", "polymarket", "gaps", "records")))
        approvals = state.get("approvals") or []
        self.needs_btn.setVisible(bool(approvals))
        if approvals:
            self.needs_btn.setText("Needs you: %s" % plural(len(approvals), "decision"))

    def _trade_card(self, trade, compact=False):
        frame, lay = _card("tradeCard", (13, 8, 13, 9))
        head = QHBoxLayout()
        head.setSpacing(8)
        lane = QLabel(trade["lane_label"].upper())
        lane.setObjectName("laneTag")
        head.addWidget(lane)
        name = _text(trade["label"] + (("  ·  " + trade["side"])
                                       if trade.get("side") else ""),
                     "tradeName")
        head.addWidget(name, 1)
        if trade.get("state") == "settled" or trade.get("pnl") is not None \
                and trade.get("state") not in ("open", "pending"):
            amount = QLabel(_signed(trade.get("pnl")))
            amount.setStyleSheet(
                "color:#8fd14f;font-weight:bold;font-size:16px;"
                if float(trade.get("pnl") or 0) > 0 else
                "color:#ff9d8a;font-weight:bold;font-size:16px;")
        else:
            amount = QLabel(_money(trade.get("cost")) + " in")
            amount.setObjectName("tradeAmount")
        head.addWidget(amount)
        lay.addLayout(head)
        if trade.get("state") in ("open", "pending"):
            worth = trade.get("worth")
            lay.addWidget(_text(
                "Worth %s %s." % (_money(worth), trade.get("worth_note")
                                  or "at the last saved price")
                if worth is not None else
                "No saved price yet — counted at what was put in.",
                "guide"))
        if trade.get("why"):
            lay.addWidget(_text(trade["why"], "guide"))
        if trade.get("detail"):
            lay.addWidget(_text(trade["detail"], "hint"))
        if not compact and trade.get("plan"):
            lay.addWidget(_text(trade["plan"], "hint"))
        if not compact and trade.get("ts"):
            lay.addWidget(_text(format_time(trade["ts"], with_date=True),
                                "hint"))
        return frame

    # -- Trades ------------------------------------------------------------

    def _trades_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)
        row = QHBoxLayout()
        row.setSpacing(7)
        title = QLabel("Trades")
        title.setObjectName("title")
        row.addWidget(title)
        row.addStretch()
        self.lane_buttons = {}
        for key, label in LANE_FILTERS:
            button = QPushButton(label)
            button.setObjectName("nav")
            button.setCheckable(True)
            button.setChecked(key == "all")
            button.clicked.connect(
                lambda _=False, k=key: self._set_lane_filter(k))
            self.lane_buttons[key] = button
            row.addWidget(button)
        auto = QPushButton("Automatic settings")
        auto.clicked.connect(self._show_strategy)
        row.addWidget(auto)
        lay.addLayout(row)
        self.trades_summary = _text("", "filterBanner")
        self.trades_summary.setFixedHeight(88)
        self.trades_summary.setWordWrap(True)
        lay.addWidget(self.trades_summary)
        top = QHBoxLayout()
        top.setSpacing(7)
        self.equity_chart = EquityChart()
        self.equity_chart.setFixedHeight(224)
        self.equity_chart.picked.connect(self._show_trade_detail)
        top.addWidget(self.equity_chart, 5)
        self.shield = RefusedShield()
        self.shield.setFixedHeight(224)
        self.shield.picked.connect(self._refusal_clicked)
        top.addWidget(self.shield, 4)
        self.gap_gauge = GapGauge()
        self.gap_gauge.setFixedHeight(224)
        top.addWidget(self.gap_gauge, 3)
        lay.addLayout(top)
        bottom = QHBoxLayout()
        bottom.setSpacing(7)
        self.trade_tiles = TradeTiles()
        self.trade_tiles.picked.connect(self._show_trade_detail)
        bottom.addWidget(self.trade_tiles, 7)
        right = QVBoxLayout()
        right.setSpacing(7)
        self.trade_detail_panel = DetailPanel("THE STORY")
        right.addWidget(self.trade_detail_panel, 1)
        self.full_detail_btn = QPushButton(
            "Full detail and success %")
        self.full_detail_btn.setObjectName("send")
        self.full_detail_btn.setEnabled(False)
        self.full_detail_btn.clicked.connect(
            lambda: self._show_trade_dialog(self._selected_trade))
        right.addWidget(self.full_detail_btn)
        bottom.addLayout(right, 5)
        lay.addLayout(bottom, 1)
        self._selected_trade = None
        return page

    def _set_lane_filter(self, key):
        self.lane_filter = key
        for name, button in self.lane_buttons.items():
            button.setChecked(name == key)
        self._refresh_trades()

    def _section(self, layout, title, note=""):
        label = QLabel(title)
        label.setObjectName("cardTitle")
        layout.addWidget(label)
        if note:
            layout.addWidget(_text(note, "hint"))

    def _refresh_trades(self):
        state = self.state
        visual = state.get("visual") or {}
        counts = visual.get("lane_counts") or {}
        key = self.lane_filter
        c = counts.get(key) or {}
        gaps = counts.get("gaps") or {}
        unified_finished = int((state.get("counts") or {})
                               .get("finished") or 0)
        poly = counts.get("polymarket") or {}
        if key == "gaps":
            summary = ("PRICE GAPS ONLY · %s saved checks · %s open · %s finished\n"
                       "Coin and Kalshi Yes+No checks are shown separately below."
                       % (format(int(c.get("judged") or 0), ","), int(c.get("open") or 0), int(c.get("finished") or 0)))
        elif key == "polymarket":
            summary = ("POLYMARKET ONLY · %s markets saved · %s checks · %s candidate refusals across %d markets · %d trades\n"
                       "Latest check: %d markets (%d clean, %d skipped). Same market is checked again over time."
                       % (format(int(poly.get("markets") or 0), ","), format(int(poly.get("checks") or 0), ","),
                          format(int(poly.get("candidate_refused") or 0), ","), int(poly.get("candidate_markets") or 0),
                          int(c.get("finished") or 0) + int(c.get("open") or 0), int(poly.get("latest_markets") or 0),
                          int(poly.get("latest_clean") or 0), int(poly.get("latest_skipped") or 0)))
        else:
            name = "ALL" if key == "all" else LANE_LABELS[key].upper() + " ONLY"
            summary = ("%s · lifetime possible-trade checks: %s passed on · %s could not buy · %s open · %s waiting · %s finished (%s)\n"
                       "Same market can be checked more than once. Polymarket: %s markets, %s checks, %s candidate refusals. Price gaps: %s checks."
                       % (name, format(int(c.get("refused") or 0), ","), int(c.get("no_fill") or 0),
                          int(c.get("open") or 0), int(c.get("pending") or 0),
                          unified_finished if key == "all" else int(c.get("finished") or 0),
                          _signed(state.get("finished") if key == "all" else c.get("finished_result") or 0),
                          format(int(poly.get("markets") or 0), ","), format(int(poly.get("checks") or 0), ","),
                          format(int(poly.get("candidate_refused") or 0), ","), format(int(gaps.get("judged") or 0), ",")))
        self.trades_summary.setText(summary)
        self.trades_summary.setStyleSheet("" if key == "all" else
            "background:rgba(90,58,8,235);color:#ffe1a8;border:2px solid #ffcf7d;"
            "border-radius:12px;padding:6px 14px;font-size:15px;font-weight:bold;")
        keep = lambda t: key == "all" or t["lane"] == key
        open_trades = [t for t in state.get("open_trades") or []
                       if keep(t)]
        finished = [t for t in state.get("finished_trades") or []
                    if keep(t)]
        total = float(state.get("finished") or 0) if key == "all" \
            else float(c.get("finished_result") or 0)
        elsewhere = ""
        other_finished = max(0, unified_finished
                             - int(c.get("finished") or 0))
        if key != "all" and not finished and other_finished:
            elsewhere = ("No %s trade has finished — %s trades "
                         "finished in other lanes (%s in all). Tap All."
                         % (LANE_LABELS[key].lower(), other_finished,
                            _signed(state.get("finished"))))
        fees = sum(float(t.get("fees") or 0) for t in finished)
        # The open trades behind the totals, named one by one, so the
        # "in trades" figure can always be checked against this list.
        extra = []
        if open_trades:
            parts = []
            for t in open_trades:
                lab = (t.get("label") or "Trade")[:44]
                if t.get("side"):
                    lab += " — " + t["side"]
                parts.append("%s: %s in · worth %s"
                             % (lab, _money(t.get("cost")),
                                _money(t.get("worth"))))
            extra.append("Open now — " + " · ".join(parts))
        all_fin = state.get("finished_trades") or []
        if key == "kalshi":
            main_f = [t for t in all_fin if t.get("raw_lane") == "kalshi"]
            reg_f = [t for t in all_fin
                     if t.get("raw_lane") == "shadow-kalshi"]
            if main_f or reg_f:
                extra.append(
                    "Kalshi is two records in one account: main lane "
                    "%d finished (%s) · registered lane %d finished "
                    "(%s) · together %s — the same money as Home."
                    % (len(main_f),
                       _signed(sum(float(t.get("pnl") or 0)
                                   for t in main_f)),
                       len(reg_f),
                       _signed(sum(float(t.get("pnl") or 0)
                                   for t in reg_f)),
                       _signed(sum(float(t.get("pnl") or 0)
                                   for t in main_f + reg_f))))
        if key == "coins" and finished:
            extra.append(
                "Coins finished (%s) is already counted inside the "
                "all-lane finished total on Home (%s) — one account, "
                "not two." % (_signed(total),
                               _signed(state.get("finished"))))
        if extra:
            self.trades_summary.setText(
                summary + "\n" + "\n".join(extra))
        self.equity_chart.set_data(finished, total, fees, elsewhere)
        refused = visual.get("refused") or {}
        self.shield.set_data(refused if key == "all" else
                             (refused.get("by_lane") or {}).get(key)
                             or {"total": 0, "groups": []})
        self.gap_gauge.setVisible(key in ("all", "gaps"))
        self.gap_gauge.set_data(visual.get("gaps") or {})
        self.trade_tiles.set_data(open_trades, finished, total)
        self.trade_tiles.empty_finished = elsewhere
        selected = self._selected_trade
        if selected is not None:
            identity = (selected.get("kind"), selected.get("id"),
                        selected.get("campaign_id"), selected.get("lane"))
            fresh = next((t for t in open_trades + finished
                          if (t.get("kind"), t.get("id"),
                              t.get("campaign_id"), t.get("lane"))
                          == identity), None)
            if fresh is None:
                self._selected_trade = None
                self.full_detail_btn.setEnabled(False)
            else:
                self._show_trade_detail(fresh)
        if self._selected_trade is None:
            self.trade_detail_panel.show(
                "", body=(elsewhere + "\n\n" if elsewhere else "")
                + "Click a trade tile, a finished bar, or a passed-on "
                  "reason. Its money and plan will show here.")

    def _refusal_clicked(self, group):
        self.trade_detail_panel.show(
            group["name"],
            [("Kept out", format(group["count"], ","), None),
             ("Money in", "$0.00", None)],
            "Newest real example: %s\n\nPassing on a bad trade is the "
            "hive doing its job. It is not a trade and not a loss."
            % (group.get("example") or "not saved in plain words"))

    def _show_trade_detail(self, trade):
        if not trade:
            return
        self._selected_trade = trade
        self.full_detail_btn.setEnabled(True)
        from .visual import GREEN as _G, RED as _R, SKY as _S
        waiting = trade.get("state") == "pending" or (
            trade.get("waiting") and not trade.get("bought"))
        label = trade.get("label") or "Trade"
        if trade.get("side") and trade["side"].lower() not in label.lower():
            label += " — " + trade["side"]
        if trade.get("state") == "settled":
            v = float(trade.get("pnl") or 0)
            lines = [("Money in", _money(trade.get("cost")), None),
                     ("Got back", _money(trade.get("got_back")), None),
                     ("Fees", _money(trade.get("fees")), None),
                     ("Result", _signed(v), _G if v >= 0 else _R)]
            body = "%s · %s · %s" % (format_time(trade.get("ts"), with_date=True), trade.get("lane_label"), trade.get("why") or "")
            if trade.get("filled"):
                body += "\nAmount bought: %s%s." % (
                    format(float(trade["filled"]), ",g"),
                    " contracts" if trade.get("lane") in ("kalshi", "polymarket") else "")
            detail = trade.get("detail") or ""
            if detail and detail.lower() not in body.lower():
                body += "\nWhat happened: " + _clean(detail, 150)
            if trade.get("plan"):
                body += "\n" + trade["plan"]
            learn = next((t for t in (self.state.get("learning_view") or {}).get("trades") or []
                          if t.get("id") == trade.get("id")), None)
            if learn:
                body += "\nLearning before next pick: " + _clean(learn["correction"], 125)
            if trade.get("got_back_derived"):
                body += ("\nGot back is money in plus the result — "
                         "this trade settled at the end, so no sale "
                         "price was saved.")
        elif waiting:
            lines = [("Bought", "$0.00", _S),
                     ("Set aside", _money(trade.get("waiting")
                                          or trade.get("cost")), None)]
            body = ("Approved, waiting for the next real price that "
                    "still passes. If it never passes, the money goes "
                    "back to cash. " + (trade.get("plan") or ""))
        else:
            cost = float(trade.get("cost") or trade.get("bought") or 0)
            worth = trade_value(trade)
            lines = [("Money in", _money(cost), None),
                     (value_label(trade).title(), _money(worth),
                      _G if worth >= cost else _R),
                     ("So far", _signed(worth - cost),
                      _G if worth >= cost else _R)]
            out = trade_outcomes(trade)
            if out:
                lines += [("If it wins", _money(out[0]) + " back", _G),
                          ("If it loses", "$0 back", _R)]
            body = valuation_words(trade) + "\n" \
                + (trade.get("why") or "") + "\n" \
                + (trade.get("plan") or "")
            extra = [trade.get("chance_line") or ""]
            extra += list(trade.get("why_lines") or [])
            if trade.get("contract_line"):
                extra.append(trade["contract_line"])
            if trade.get("accuracy_line"):
                extra.append(trade["accuracy_line"])
            extra = [e for e in extra if e]
            if extra:
                body += "\n" + "\n".join(extra)
        if trade.get("state") == "settled":
            extra = [trade.get("chance_line") or ""]
            extra += list(trade.get("why_lines") or [])
            if trade.get("contract_line"):
                extra.append(trade["contract_line"])
            if trade.get("accuracy_line"):
                extra.append(trade["accuracy_line"])
            extra = [e for e in extra if e and e not in body]
            if extra:
                body += "\n" + "\n".join(extra)
        if trade.get("ts") and format_time(trade["ts"], with_date=True) not in body:
            body += "\n" + format_time(trade["ts"], with_date=True)
        self.trade_detail_panel.show(label, lines, body.strip())

    def _show_trade_dialog(self, trade):
        if not trade:
            return None
        from .visual_data import trade_facts
        from .plan_controls import apply_trade_plan, plan_control
        dialog = QDialog(self)
        dialog.setWindowTitle("Trade detail and plan")
        dialog.resize(1020, 700)
        dialog.setStyleSheet("QDialog{background:#071613;}")
        lay = QVBoxLayout(dialog)
        lay.setSpacing(8)
        detail = TradeDetail()
        # Typed identity: a price-gap trade's id belongs to its own
        # table and must never load the pick that shares the number.
        pick_id = None if trade.get("kind") == "arb" else trade.get("id")
        detail.set_data(trade, trade_facts(self.farm, pick_id)
                        if pick_id else {})
        lay.addWidget(detail, 1)
        control = (plan_control(self.farm, pick_id) if pick_id else
                   {"kind": "none",
                    "why": "Both sides finish together under their "
                           "saved terms; there is no safe slider "
                           "for this trade."
                    if trade.get("kind") == "arb" else
                    "This trade finishes under its saved rules. "
                    "There is no safe slider for it."})
        closed_waiting = bool(
            control.get("closed_waiting")
            or trade.get("valuation_state") == "closed_waiting")
        if closed_waiting and not control.get("closed_waiting"):
            control = {"kind": "none", "closed_waiting": True,
                       "why": "This market is already closed, waiting "
                              "for its result. There is nobody to "
                              "sell to and its plan cannot change "
                              "anything now, so the plan sliders and "
                              "Stop this trade are off. It finishes "
                              "by itself when the result lands."}
        preview = _text("", "guide")
        sliders = {}
        if control["kind"] in ("kalshi", "coins", "polymarket"):
            lay.addWidget(_text("DUBHUB set this trade's plan itself. No action is needed.", "guide"))
            override_btn = QPushButton("Optional override (not needed)")
            override = QWidget(); override_lay = QVBoxLayout(override)
            override_lay.setContentsMargins(0,0,0,0); override.hide()
            override_btn.clicked.connect(lambda: override.setVisible(not override.isVisible()))
            lay.addWidget(override_btn); lay.addWidget(override)
            override_lay.addWidget(_text(
                "Optional override for this trade only. Stop-loss is "
                "the loss that gets it out; take-profit is the gain "
                "that sells it. Nothing here is required.", "guide"))
            if control["kind"] == "kalshi":
                fields = (("stop_pct", "Get out if it loses", 1, 100,
                           control["stop_pct"], "% of the money in"),
                          ("profit_pct", "Take profit at", 1, 200,
                           control["profit_pct"], "% made"),
                          ("exit_seconds", "Time limit: get out with",
                           0, 600,
                           control.get("exit_seconds_left") or 0,
                           "seconds left (0 = no time limit)"))
            elif control["kind"] == "polymarket":
                fields = (("early_sell_cents", "Sell early if a buyer offers", 50, 99,
                           control["early_sell_bid"] * 100,
                           "¢ or better for every share"),)
            else:
                fields = (("goal_pct", "Profit goal", 1, 50,
                           control["goal_pct"], "%"),
                          ("drawdown_pct", "Get out if it falls", 1, 50,
                           control["drawdown_pct"], "%"))
            for key, name, lo, hi, value, unit in fields:
                row = QHBoxLayout()
                label = QLabel(name)
                label.setMinimumWidth(230)
                row.addWidget(label)
                slider = QSlider(Qt.Horizontal)
                slider.setRange(lo, hi)
                slider.setValue(int(round(value)))
                row.addWidget(slider, 1)
                shown = QLabel("")
                shown.setMinimumWidth(240)
                row.addWidget(shown)
                sliders[key] = (slider, shown, unit)
                override_lay.addLayout(row)

            hold = None
            if control["kind"] == "kalshi":
                hold = QCheckBox("Hold to the end instead of the stop, profit and time limits")
                hold.setChecked(bool(control.get("hold_to_settlement")))
                override_lay.addWidget(hold)
            def _preview():
                bits = []
                for key, (slider, shown, unit) in sliders.items():
                    shown.setText("%d %s" % (slider.value(), unit))
                    bits.append("%d %s" % (slider.value(), unit))
                preview.setText(
                    "If you apply: this trade only, from the next "
                    "check — " + " · ".join(bits)
                    + ". Nothing is sold by clicking Apply.")
            for slider, _s, _u in sliders.values():
                slider.valueChanged.connect(lambda _v: _preview())
            _preview()
            override_lay.addWidget(preview)
            row = QHBoxLayout()
            apply_btn = QPushButton("Apply this plan")
            apply_btn.setObjectName("send")

            def _apply():
                if control["kind"] == "kalshi":
                    seconds = sliders["exit_seconds"][0].value()
                    result = apply_trade_plan(
                        self.farm, trade["id"],
                        stop_pct=sliders["stop_pct"][0].value(),
                        profit_pct=sliders["profit_pct"][0].value(),
                        exit_seconds_left=seconds or None,
                        hold_to_settlement=hold.isChecked() if hold else None)
                elif control["kind"] == "polymarket":
                    result = apply_trade_plan(
                        self.farm, trade["id"],
                        early_sell_bid=sliders["early_sell_cents"][0].value() / 100)
                else:
                    result = apply_trade_plan(
                        self.farm, trade["id"],
                        goal_pct=sliders["goal_pct"][0].value(),
                        drawdown_pct=sliders["drawdown_pct"][0].value())
                preview.setText(result["text"])
                self.refresh_all()
            apply_btn.clicked.connect(_apply)
            row.addWidget(apply_btn)
            row.addStretch()
            override_lay.addLayout(row)
        else:
            lay.addWidget(_text(control.get("why") or "", "guide"))
        actions = QHBoxLayout()
        if trade.get("id") and trade.get("kind") != "arb":
            story_btn = QPushButton("Open trade record")
            def _story():
                story = hive_coordinator(self.farm).trade_story(
                    trade["id"]) or {}
                box = QDialog(dialog)
                box.setWindowTitle("Trade record")
                box.resize(760, 560)
                bl = QVBoxLayout(box)
                view = QPlainTextEdit()
                view.setReadOnly(True)
                lines = [story.get("text") or "No record saved yet.",
                         story.get("keeper") or "", ""]
                lines += ["%s — %s" % (e.get("when"), e.get("text"))
                          for e in story.get("entries") or []]
                view.setPlainText("\n".join(lines))
                bl.addWidget(view, 1)
                done = QPushButton("Close")
                done.clicked.connect(box.accept)
                bl.addWidget(done)
                self.trade_story_dialog = box
                box.show()
            story_btn.clicked.connect(_story)
            actions.addWidget(story_btn)
        if closed_waiting and trade.get("bought"):
            stop_btn = QPushButton("Stop this trade — market closed")
            stop_btn.setEnabled(False)
            stop_btn.setToolTip(
                "The market already closed. It finishes by itself "
                "when the result lands.")
            actions.addWidget(stop_btn)
            self.trade_stop_btn = stop_btn
        elif trade.get("state") == "open" and trade.get("bought"):
            stop_btn = QPushButton("Stop this trade")
            stop_btn.setObjectName("stopButton")
            def _stop_trade():
                sell = trade.get("sell_now")
                preview_text = (
                    "Last proven book could sell it for about %s "
                    "after fees. %s" % (_money(sell),
                                        valuation_words(trade))
                    if sell is not None else
                    "No fresh sell-now price is proven. " +
                    valuation_words(trade))
                answer = QMessageBox.question(
                    dialog, "Stop this trade?",
                    preview_text + "\n\nStop only this fake-money "
                    "trade now? Planned sells on other trades stay "
                    "automatic.")
                if answer != QMessageBox.Yes:
                    return
                picks = self.farm.trading.picks
                if trade.get("kind") == "arb":
                    result = picks.kill_arb_by_joshua(
                        trade["id"], by_joshua=True)
                elif trade.get("kind") == "campaign":
                    result = self.farm.spot.kill_campaign(
                        trade["campaign_id"], by_joshua=True)
                else:
                    result = picks.kill_pick_by_joshua(
                        trade["id"], by_joshua=True)
                preview.setText(result.get("text")
                                or result.get("reason") or "")
                self.refresh_all()
            stop_btn.clicked.connect(_stop_trade)
            actions.addWidget(stop_btn)
        actions.addStretch()
        lay.addLayout(actions)
        lay.addWidget(preview)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        lay.addWidget(close)
        self.trade_dialog = dialog
        self.trade_dialog_detail = detail
        dialog.show()
        return dialog

    def _show_strategy(self):
        """Automatic settings, read-only. No tuning homework."""
        from .plan_controls import current_strategy
        c = current_strategy(self.farm)
        dialog = QDialog(self); dialog.setWindowTitle("Automatic settings")
        dialog.resize(860, 720); dialog.setStyleSheet("QDialog{background:#071613;}")
        lay = QVBoxLayout(dialog); lay.setSpacing(10)
        lay.addWidget(_text("DUBHUB sets each pick itself", "cardTitle"))
        lay.addWidget(_text(
            "You do not need to change anything. The coordinator and crews "
            "choose the actual size and plan for every pick from its price, "
            "fees, time left, available buyers/sellers, and learning. "
            "Manual tuning would fight that learning, so there are no "
            "strategy sliders here.\n\n"
            "See Learning for what changed, why, before → after, and the "
            "effect on the next pick.", "plainText"))
        lines = [
            "There is no set of settings affecting almost all trades.",
            "",
            "• Each pick's own crew sets its size, price bar, stop, take-profit, pause and time from that real market, book, exact fees, time left, evidence and learning records.",
            "• The coordinator uses actual cash and competing picks. Money already on the same shared bet shrinks a new pick in context; there are no fixed pots, global caps, daily-loss stop or strategy sliders.",
            "• Every trade has its own Records Keeper. The main keeper indexes it without overwriting evidence, and learning reads those records plus all recorded real data before the next pick.",
            "• Open a trade to see its own settings and why. Learning shows record reviewed → pattern → correction → next pick affected → result since.",
            "• Set aside: " + vault_status(self.farm)["plain"],
            "",
            "Only real choices stay in Settings: fake amount, lanes on/off, watcher, backup, and Emergency Stop. No profit is guaranteed."]
        lay.addWidget(_text(chr(10).join(lines), "plainText"), 1)
        row = QHBoxLayout()
        learn = QPushButton("See Learning"); learn.setObjectName("send")
        learn.clicked.connect(lambda: (dialog.accept(), self.show_screen("Learning")))
        row.addWidget(learn)
        close = QPushButton("Close"); close.clicked.connect(dialog.accept); row.addWidget(close)
        row.addStretch(); lay.addLayout(row)
        self.strategy_dialog = dialog; dialog.show(); return dialog

    # -- Learning -----------------------------------------------------------
    # Simple cards, one question a card (2026-12-17: the dense text
    # dump this replaced clipped RESULTS SINCE off the bottom and
    # cut every trade reason with an ellipsis).  Big plain heading,
    # a few short lines, NO inner card scroll: on Joshua's real XP
    # data the cards scrolled 30-89px inside and hid their own
    # content, and the bottom accuracy strip was small dense text.
    # Lists are capped with an honest "+N more saved" line instead
    # of hiding behind a scrollbar.  Finished trades page one at
    # a time.  Accuracy is one plain card a platform -- Kalshi,
    # Polymarket, Coins, never blended -- plus what finished
    # trades did.
    def _learn_card(self, title):
        frame, inner = _card(margins=(14, 9, 14, 10))
        head = _text(title)
        head.setStyleSheet("font-size:17px; font-weight:bold; "
                           "color:#a9e8cf;")
        inner.addWidget(head)
        lay = QVBoxLayout()
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(2)
        inner.addLayout(lay, 1)
        return frame, lay

    @staticmethod
    def _learn_line(lay, text, kind=""):
        label = _text(str(text))
        label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        label.setStyleSheet(
            "font-size:23px; font-weight:bold; color:#f5f9ec;"
            if kind == "big" else
            "font-size:15px; font-weight:bold; color:#f2f7e9; "
            "margin-top:0px;" if kind == "name" else
            "font-size:15px; font-weight:bold; color:#ffe9a8;"
            if kind == "verdict" else
            "font-size:13px; color:#b9cbb6;" if kind == "note" else
            "font-size:13.5px; color:#d8e8d2;" if kind == "why" else
            "font-size:14.5px; color:#e6f0df;")
        lay.addWidget(label)
        return label

    def _learning_page(self):
        page = QWidget(); lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0); lay.setSpacing(7)
        top = QHBoxLayout(); top.setSpacing(14)
        title = QLabel("Learning — what DUBHUB has learned")
        title.setObjectName("title")
        top.addWidget(title)
        guide = _text("One job for this screen: what the program "
                      "has learned, and whether its picks are "
                      "getting better than its own earlier ones — "
                      "per platform, never blended. The scores and "
                      "workings live under Details.", "guide")
        top.addWidget(guide, 1)
        # Three views, exactly one on screen (v2.4.2 redesign --
        # Joshua: the old screen crammed the whole map and a
        # wall of numbered cards into one view).  Overview is
        # the opening view: three large platform cards and
        # nothing else competing with them.
        self._learn_view_btns = {}
        for name, label in (("overview", "Overview"),
                            ("details", "Details"),
                            ("map", "Map")):
            btn = QPushButton(label)
            btn.setFixedSize(120, 40)
            btn.setCheckable(True)
            btn.clicked.connect(
                lambda _=False, n=name: self._show_learn_view(n))
            self._learn_view_btns[name] = btn
            top.addWidget(btn)
        lay.addLayout(top)
        # -- Overview: one large card per platform --------------
        self.learn_overview_box = QWidget()
        ov_lay = QVBoxLayout(self.learn_overview_box)
        ov_lay.setContentsMargins(0, 0, 0, 0); ov_lay.setSpacing(10)
        self._learn_overview_bodies = {}
        for platform, label in (("kalshi", "Kalshi"),
                                ("polymarket", "Polymarket"),
                                ("coins", "Coins")):
            frame, inner = _card(margins=(18, 14, 18, 14))
            head = _text(label)
            head.setStyleSheet("font-size:21px; font-weight:bold; "
                               "color:#a9e8cf;")
            inner.addWidget(head)
            body = QVBoxLayout()
            body.setContentsMargins(0, 4, 0, 0)
            body.setSpacing(5)
            inner.addLayout(body, 1)
            self._learn_overview_bodies[platform] = body
            ov_lay.addWidget(frame, 1)
        lay.addWidget(self.learn_overview_box, 1)
        # -- Map: one platform at a time inside the widget ------
        self.learn_map_box = QWidget()
        self.learn_map_box.hide()
        map_lay = QVBoxLayout(self.learn_map_box)
        map_lay.setContentsMargins(0, 0, 0, 0); map_lay.setSpacing(6)
        self.learn_map = LearningMap()
        self.learn_map.picked.connect(self._learn_map_picked)
        map_lay.addWidget(self.learn_map, 1)
        self.learn_map_detail = _text(
            "Tap a platform to open its crew; tap any box there "
            "for what it reviewed, what it found, what changed, "
            "and which picks it touched.", "plainText")
        self.learn_map_detail.setFixedHeight(86)
        map_lay.addWidget(self.learn_map_detail)
        lay.addWidget(self.learn_map_box, 1)
        # -- Details: the numbered cards and scores -------------
        self.learn_cards_box = QWidget()
        self.learn_cards_box.hide()
        lay.addWidget(self.learn_cards_box, 1)
        cards_lay = QVBoxLayout(self.learn_cards_box)
        cards_lay.setContentsMargins(0, 0, 0, 0)
        cards_lay.setSpacing(7)
        lay = cards_lay
        self._learn_bodies = {}
        cards = {}
        for key, name in (("reviewed", "1 · What it reviewed"),
                          ("found", "2 · What it found"),
                          ("changed", "3 · What changed"),
                          ("picks", "4 · Picks affected"),
                          ("results", "5 · Results since")):
            cards[key], self._learn_bodies[key] = self._learn_card(name)
        # Finished trades: one whole trade at a time, with a pager.
        frame, inner = _card(margins=(14, 9, 14, 10))
        head_row = QHBoxLayout(); head_row.setSpacing(6)
        head = _text("Each finished trade → next pick")
        head.setStyleSheet("font-size:17px; font-weight:bold; "
                           "color:#a9e8cf;")
        head_row.addWidget(head, 1)
        self._learn_page_label = _text("", "guide")
        head_row.addWidget(self._learn_page_label)
        for word, step in (("‹", -1), ("›", 1)):
            button = QPushButton(word)
            button.setFixedSize(34, 26)
            button.clicked.connect(
                lambda _=False, n=step: self._learn_turn(n))
            head_row.addWidget(button)
        inner.addLayout(head_row)
        self._learn_bodies["trade"] = QVBoxLayout()
        self._learn_bodies["trade"].setContentsMargins(0, 2, 0, 0)
        self._learn_bodies["trade"].setSpacing(2)
        inner.addLayout(self._learn_bodies["trade"], 1)
        cards["trade"] = frame
        self._learn_index = 0
        self._learn_trades = []
        # Accuracy: one plain card a platform, never blended,
        # plus what finished trades did.  This row replaces the
        # small dense bottom strip.
        for key, name in (("acc_kalshi", "6 · Accuracy — Kalshi"),
                          ("acc_polymarket",
                           "Accuracy — Polymarket"),
                          ("acc_coins", "Accuracy — Coins"),
                          ("acc_errors",
                           "What finished trades did")):
            cards[key], self._learn_bodies[key] = \
                self._learn_card(name)
        # Own-past tracking: is each platform predicting better
        # than its own previous trades?  One card a platform,
        # never blended; the market price is only the honesty
        # check underneath (Joshua, 2026-12-18).
        for key, name in (("track_kalshi",
                           "7 · Beating its own past — Kalshi"),
                          ("track_polymarket",
                           "Beating its own past — Polymarket"),
                          ("track_coins",
                           "Beating its own past — Coins")):
            cards[key], self._learn_bodies[key] = \
                self._learn_card(name)
        row = QHBoxLayout(); row.setSpacing(7)
        row.addWidget(cards["reviewed"], 10)
        row.addWidget(cards["found"], 12)
        row.addWidget(cards["changed"], 10)
        lay.addLayout(row, 14)
        row = QHBoxLayout(); row.setSpacing(7)
        row.addWidget(cards["picks"], 12)
        row.addWidget(cards["results"], 9)
        row.addWidget(cards["trade"], 12)
        lay.addLayout(row, 19)
        row = QHBoxLayout(); row.setSpacing(7)
        row.addWidget(cards["acc_kalshi"], 12)
        row.addWidget(cards["acc_polymarket"], 11)
        row.addWidget(cards["acc_coins"], 10)
        row.addWidget(cards["acc_errors"], 10)
        lay.addLayout(row, 16)
        row = QHBoxLayout(); row.setSpacing(7)
        row.addWidget(cards["track_kalshi"], 12)
        row.addWidget(cards["track_polymarket"], 11)
        row.addWidget(cards["track_coins"], 10)
        lay.addLayout(row, 13)
        self._learning_signature = None
        self._show_learn_view("overview")
        return page

    def _show_learn_view(self, name):
        """Exactly one Learning view on screen: the plain
        Overview (the opening view), the Details (scores and
        workings), or the Map (one platform's crew at a time)."""
        self.learn_overview_box.setVisible(name == "overview")
        self.learn_cards_box.setVisible(name == "details")
        self.learn_map_box.setVisible(name == "map")
        for key, btn in self._learn_view_btns.items():
            btn.setChecked(key == name)
        if name == "map":
            d = self.state.get("learning_view") or {}
            self.learn_map.set_data(
                d.get("map_graph") or d.get("map") or {})
            lib = d.get("library") or {}
            packets = lib.get("packets") or []
            history_rows = sum(int(pk.get("rows") or 0)
                                for pk in packets)
            self.learn_map_detail.setText(
                "Learning from %s rows of real history plus its own "
                "trades, kept per platform. Tap a platform to open "
                "its crew." % format(history_rows, ","))

    def _learn_map_picked(self, node):
        self.learn_map_detail.setText(node.get("detail") or "")

    def _learn_turn(self, step):
        if self._learn_trades:
            self._learn_index = min(
                len(self._learn_trades) - 1,
                max(0, self._learn_index + step))
            self._paint_learn_trade()

    def _paint_learn_trade(self):
        lay = self._learn_bodies["trade"]
        _clear(lay)
        trades = self._learn_trades
        if not trades:
            self._learn_page_label.setText("")
            self._learn_line(lay, "No finished trade yet.")
            lay.addStretch()
            return
        self._learn_index = min(self._learn_index, len(trades) - 1)
        t = trades[self._learn_index]
        self._learn_page_label.setText(
            "%d of %d" % (self._learn_index + 1, len(trades)))
        self._learn_line(
            lay, "%s · %s" % (format_time(t.get("ts"), with_date=True,
                                          with_zone=True),
                              t.get("lane") or "Trading"), "note")
        self._learn_line(
            lay, "%s — %s on %s in" % (t.get("title"),
                                       _signed(t.get("pnl")),
                                       _money(t.get("cost"))), "name")
        self._learn_line(lay, t.get("next_short")
                         or t.get("next_text")
                         or t.get("correction") or "")
        why = list(t.get("why_lines") or [])
        for line in why[:2]:
            self._learn_line(lay, "• " + line, "why")
        if len(why) > 2:
            self._learn_line(
                lay, "+ %d more saved reasons for this pick."
                % (len(why) - 2), "note")
        lay.addStretch()

    def _refresh_learning(self):
        if not hasattr(self, "_learn_bodies"):
            return
        d = self.state.get("learning_view") or {}
        signature = json.dumps(d, sort_keys=True, default=str)
        if signature == self._learning_signature:
            return
        self._learning_signature = signature
        if hasattr(self, "learn_map"):
            self.learn_map.set_data(
                d.get("map_graph") or d.get("map") or {})
        # Overview cards (the opening view): one platform a
        # card -- is it beating its own past, what changed
        # lately, the values its workers are using now.  Plain
        # words only; the scores live in Details.
        bodies0 = getattr(self, "_learn_overview_bodies", {})
        if bodies0:
            line0 = self._learn_line
            overview = (d.get("overview") or {}).get(
                "platforms") or {}
            for platform, lay0 in bodies0.items():
                _clear(lay0)
                entry = overview.get(platform) or {}
                if entry.get("standing"):
                    line0(lay0, entry["standing"], "verdict")
                for text in (entry.get("changed") or [])[:3]:
                    line0(lay0, "• " + str(text), "why")
                for text in (entry.get("values") or [])[:3]:
                    line0(lay0, str(text), "note")
                lay0.addStretch()
        review, since = d.get("review"), d.get("since") or {}
        bodies, line = self._learn_bodies, self._learn_line
        for key in ("reviewed", "found", "changed", "picks", "results"):
            _clear(bodies[key])
        if not review:
            line(bodies["reviewed"],
                 "No learning review saved yet.")
            line(bodies["reviewed"],
                 "Nothing is invented meanwhile.", "note")
            for key in ("found", "changed", "picks", "results"):
                line(bodies[key], "Nothing saved yet.", "note")
        else:
            lay = bodies["reviewed"]
            line(lay, "%s saved records" % format(review["total"], ","),
                 "big")
            line(lay, "Reviewed %s · %s"
                 % (visual_ago(review["ts"]),
                    format_time(review["ts"], with_date=True,
                                with_zone=True)), "note")
            sources = review.get("sources") or []
            for x in sources[:4]:
                line(lay, "%s  %s" % (format(x["count"], ","), x["name"]))
            if len(sources) > 4:
                line(lay, "+ %d more kinds of saved records"
                     % (len(sources) - 4), "note")
            lay = bodies["found"]
            found_cards = list(d.get("cards") or [])
            hidden = 0
            for c in found_cards[:2]:
                line(lay, c["name"], "name")
                pattern = list(c.get("pattern_lines")
                               or [c.get("pattern")])
                for x in pattern[:2]:
                    line(lay, "• " + str(x))
                hidden += max(0, len(pattern) - 2)
            hidden += max(0, len(found_cards) - 2)
            if hidden:
                line(lay, "+ %d more saved findings."
                     % hidden, "note")
            lay = bodies["changed"]
            for c in found_cards[:2]:
                line(lay, c["name"], "name")
                for x in (c.get("change_lines")
                          or [c.get("changed")])[:2]:
                    line(lay, x)
            lay = bodies["picks"]
            line(lay, "%s checks · learning applied to %s · kept "
                      "out %s by itself"
                 % (format(since.get("checked") or 0, ","),
                    since.get("applied") or 0,
                    since.get("decisive") or 0), "note")
            rows = since.get("affected_rows") or []
            if not rows:
                line(lay, "No later pick has a saved learning "
                          "change yet.")
            for r in rows[:3]:
                line(lay, "• %s — %s · %s%s" % (
                    r.get("name"), r.get("state"),
                    r.get("effect_short") or r.get("effect"),
                    " · learning made the difference"
                    if r.get("decisive") else ""), "why")
            if len(rows) > 3:
                line(lay, "+ %d more affected picks saved."
                     % (len(rows) - 3), "note")
            lay = bodies["results"]
            line(lay, "%d finished · %s"
                 % (since.get("finished") or 0,
                    _signed(since.get("finished_result") or 0)), "big")
            line(lay, "%d open · %d waiting"
                 % (since.get("open") or 0, since.get("waiting") or 0))
            line(lay, "Too few to prove learning works. "
                      "No guarantee.", "note")
            self.loss_chart = LossChart()
            self.loss_chart.setFixedHeight(62)
            self.loss_chart.set_data(d.get("chronological") or [])
            lay.addWidget(self.loss_chart)
            line(lay, d.get("loss_plain") or "", "note")
        for key in ("reviewed", "found", "changed", "picks", "results"):
            bodies[key].addStretch()
        # Accuracy cards: one platform a card, verdict first.
        acc_cards = {c.get("lane"): c for c in
                     d.get("accuracy_cards") or []
                     if isinstance(c, dict)}
        for lane in ("kalshi", "polymarket", "coins", "errors"):
            lay = bodies["acc_" + lane]
            _clear(lay)
            card = acc_cards.get(lane) or {}
            if card.get("verdict"):
                line(lay, card["verdict"], "verdict")
            lines = list(card.get("lines") or [])
            if not lines:
                line(lay, "Nothing saved yet.", "note")
            for text in lines[:5]:
                line(lay, text, "why")
            lay.addStretch()
        # Own-past tracking cards: same shape, verdict first.
        track_cards = {c.get("lane"): c for c in
                       d.get("tracking_cards") or []
                       if isinstance(c, dict)}
        for lane in ("kalshi", "polymarket", "coins"):
            lay = bodies["track_" + lane]
            _clear(lay)
            card = track_cards.get(lane) or {}
            if card.get("verdict"):
                line(lay, card["verdict"], "verdict")
            lines = list(card.get("lines") or [])
            if not lines:
                line(lay, "Nothing saved yet.", "note")
            for text in lines[:5]:
                line(lay, text, "why")
            lay.addStretch()
        self._learn_trades = d.get("trades") or []
        self._paint_learn_trade()

    # -- Work --------------------------------------------------------------

    def _work_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)
        frame, inner = _card("next", (14, 8, 14, 9))
        head = QHBoxLayout()
        title = QLabel("Give the hive a job")
        title.setObjectName("cardTitle")
        head.addWidget(title)
        self.source_label = _text("", "guide")
        head.addWidget(self.source_label, 1)
        for label, fn in (
                ("Change folder", lambda: self.pick_folder("source")),
                ("Output folder", lambda: self.pick_folder("output")),
                ("Open output", lambda: _open_path(self.output()))):
            button = QPushButton(label)
            button.clicked.connect(fn)
            head.addWidget(button)
        inner.addLayout(head)
        row = QHBoxLayout()
        row.setSpacing(8)
        for label, request in (
                ("▦  Template pack — checked pack + cover + listing",
                 "package templates ready to sell from the work folder"),
                ("☰  Catalog my folder — a list of everything in it",
                 "catalog the work folder"),
                ("⧉  Find duplicates — finds copies, moves nothing",
                 "find duplicate files in the work folder")):
            button = QPushButton(label)
            button.setMinimumHeight(36)
            button.clicked.connect(
                lambda _=False, r=request: self._submit_request(r))
            row.addWidget(button, 1)
        inner.addLayout(row)
        lay.addWidget(frame)
        middle = QHBoxLayout()
        middle.setSpacing(7)
        self.hive_map = HiveLive()
        self.hive_map.big = True
        middle.addWidget(self.hive_map, 2)
        self.base_detail = BaseDetail()  # click target state only
        # Joshua, 2026-12-17: he must SEE it working -- crews,
        # reviews, records, choices, learning and settings.
        # Pictures first, one clear click for detail; never the
        # dense text dump this replaced.
        self.work_live = WorkLivePanel()
        self.hive_map.picked.connect(self._work_base_picked)
        middle.addWidget(self.work_live, 3)
        lay.addLayout(middle, 1)
        self.work_strip = QVBoxLayout()
        self.work_strip.setSpacing(5)
        lay.addLayout(self.work_strip)
        return page

    def _refresh_work(self):
        state = self.state
        source = self.source()
        self.source_label.setText(
            "Your work folder: %s" % (_short_path(source)
                                      or "not picked yet"))
        self.source_label.setToolTip(
            "Work folder: %s\nOutput: %s" % (source or "not picked",
                                              self.output()))
        visual = state.get("visual") or {}
        self.hive_map.set_data(visual.get("bases") or [])
        if self.base_detail.base:
            key = self.base_detail.base["key"]
            fresh = next((b for b in visual.get("bases") or []
                          if b["key"] == key), None)
            if fresh:
                drone = self.base_detail.drone
                self.base_detail.base = fresh
                if drone:
                    self.base_detail.drone = next(
                        (d for d in fresh.get("crew") or []
                         if d["name"] == drone["name"]), None)
        self._refresh_live_work(state)
        lay = self.work_strip
        _clear(lay)
        approvals = state.get("approvals") or []
        if approvals:
            row_data = approvals[0]
            frame, inner = _card("next", (14, 7, 14, 8))
            row = QHBoxLayout()
            row.addWidget(_text(
                "Needs you (%d): %s" % (
                    len(approvals),
                    _clean(row_data.get("detail"), 220)
                    or "a decision is waiting"), "plainText"), 1)
            yes = QPushButton("Yes, do this one thing")
            yes.clicked.connect(
                lambda _=False, i=row_data["id"]: self._approve(i))
            no = QPushButton("No")
            no.clicked.connect(
                lambda _=False, i=row_data["id"]: self._reject(i))
            row.addWidget(yes)
            row.addWidget(no)
            inner.addLayout(row)
            lay.addWidget(frame)
        jobs = state.get("jobs") or []
        running = [j for j in jobs if str(j.get("status", "")).lower()
                   in ("running", "working", "queued", "started")]
        failed = [j for j in jobs if str(j.get("status", "")).lower()
                  in ("failed", "error", "needs_you", "needs you",
                      "blocked")]
        done = [j for j in jobs if j not in running and j not in failed]
        row = QHBoxLayout()
        row.setSpacing(7)
        if running:
            row.addWidget(_text(
                "Working now: %s" % running[0]["title"],
                "plainText"), 1)
        elif failed or done:
            row.addWidget(_text(
                "Needs you / failed" if failed else "Finished jobs",
                "cardTitle"))
            for job in (failed + done)[:3]:
                frame, inner = _card("tradeCard", (12, 6, 12, 7))
                inner.addWidget(_text(job["title"], "tradeName"))
                inner.addWidget(_text(
                    _clean(job.get("summary"), 110)
                    or str(job.get("status") or "done"), "hint"))
                if job.get("output") and Path(job["output"]).exists():
                    open_btn = QPushButton("Open the files")
                    open_btn.clicked.connect(
                        lambda _=False, p=job["output"]: _open_path(p))
                    inner.addWidget(open_btn)
                elif job.get("output"):
                    inner.addWidget(_text(
                        "The saved output is missing.", "hint"))
                row.addWidget(frame, 1)
        else:
            row.addWidget(_text(
                "The Files crew is waiting — the trading crews keep "
                "working by themselves. Give the hive a job above, "
                "or type one on Home.", "plainText"), 1)
        lay.addLayout(row)

    def _work_base_picked(self, base):
        self.base_detail.set_base(base)
        self.work_live.show_base(base)

    def _refresh_live_work(self, state):
        self.work_live.set_data(state)

    def _job_card(self, job):
        frame, lay = _card("tradeCard", (13, 8, 13, 9))
        lay.addWidget(_text(job["title"], "tradeName"))
        if job.get("summary"):
            lay.addWidget(_text(job["summary"], "guide"))
        return frame

    # -- Settings -----------------------------------------------------------

    def _accounts_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        title = QLabel("Accounts")
        title.setObjectName("title")
        lay.addWidget(title)
        frame, inner = _card(margins=(18, 14, 18, 16))
        inner.setSpacing(9)
        inner.addWidget(_text("Paper account", "cardTitle"))
        self.accounts_money = _text("", "accountMoney")
        inner.addWidget(self.accounts_money, 1)
        lay.addWidget(frame, 3)
        frame, inner = _card(margins=(18, 14, 18, 16))
        inner.setSpacing(9)
        inner.addWidget(_text("Platform accounts", "cardTitle"))
        self.accounts_lanes = _text("", "accountMoney")
        inner.addWidget(self.accounts_lanes, 1)
        lay.addWidget(frame, 4)
        # Joshua's rule (2026-12-19): the Accounts tab is for
        # accounts.  Records, proof and analytics live on the
        # screens whose job they are -- they do not appear here
        # in any form, not even behind a toggle.
        self._accounts_cache = (0.0, None)
        return page

    def _refresh_accounts(self):
        """Accounts data walks the graded record (the governor's
        verdicts), so it is cached for two minutes: the screen
        never freezes on a refresh, and the numbers it shows are
        never more than two minutes old."""
        now = time.time()
        ts, view = getattr(self, "_accounts_cache", (0.0, None))
        if view is None or now - ts > 120:
            try:
                from .accounts import accounts_view
                view = accounts_view(self.farm, now)
            except Exception:
                view = None
            self._accounts_cache = (now, view)
        if not view:
            self.accounts_money.setText(
                "The account record could not be read just now.")
            return
        opening = view.get("opening") or {}
        self.accounts_money.setText(opening.get("summary") or "")
        self.accounts_lanes.setText(
            "\n\n".join(opening.get("blocks") or []))

    def _settings_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)
        title = QLabel("Settings")
        title.setObjectName("title")
        lay.addWidget(title)
        lay.addWidget(_text(
            "DUBHUB and learning set trade size and plans automatically. "
            "No strategy sliders or tuning. These are the only real choices.", "guide"))

        frame, inner = _card(margins=(14, 6, 14, 7))
        self.amount_label = _text("", "plainText")
        inner.addWidget(self.amount_label)
        row = QHBoxLayout()
        row.setSpacing(7)
        self.amount_box = QLineEdit()
        self.amount_box.setPlaceholderText("New fake amount, example 1000")
        self.amount_box.setMaximumWidth(260)
        row.addWidget(self.amount_box)
        change = QPushButton("Change fake amount")
        change.clicked.connect(self._change_amount)
        row.addWidget(change)
        row.addStretch()
        inner.addLayout(row)
        inner.addWidget(_text(
            "This adds fake money or takes fake money out and writes "
            "it down. It never rewrites a trade.", "hint"))
        lay.addWidget(frame)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("What is on", "cardTitle"))
        inner.addWidget(_text(
            "Turning a lane off stops new trades there. A trade "
            "already open stays watched and finishes by its plan.",
            "guide"))
        row = QHBoxLayout()
        self.lane_boxes = {}
        for key, label in (("kalshi_on", "Kalshi"),
                           ("coins_on", "Coins"),
                           ("polymarket_on", "Polymarket"),
                           ("gaps_on", "Price gaps")):
            box = QCheckBox(label)
            box.toggled.connect(lambda _v: setattr(self, "_lanes_dirty", True))
            self.lane_boxes[key] = box
            row.addWidget(box)
        save_lanes = QPushButton("Save on/off")
        def _save_lanes():
            from .plan_controls import apply_strategy
            apply_strategy(self.farm, **{
                k: v.isChecked() for k, v in self.lane_boxes.items()})
            self._lanes_dirty = False
            self.refresh_all()
        save_lanes.clicked.connect(_save_lanes)
        row.addWidget(save_lanes)
        today = QPushButton("See today")
        today.clicked.connect(self._show_today)
        row.addWidget(today)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Background watcher", "cardTitle"))
        self.watcher_label = _text(
            "Keeps checking with this window closed.", "guide")
        inner.addWidget(self.watcher_label)
        row = QHBoxLayout()
        row.setSpacing(7)
        self.watcher_on_btn = QPushButton("Turn watcher on")
        self.watcher_on_btn.clicked.connect(lambda: self._set_watcher(True))
        self.watcher_off_btn = QPushButton("Turn watcher off")
        self.watcher_off_btn.clicked.connect(lambda: self._set_watcher(False))
        row.addWidget(self.watcher_on_btn)
        row.addWidget(self.watcher_off_btn)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Local model (optional)", "cardTitle"))
        inner.addWidget(_text(
            "No model is picked for you, and trading and file work run "
            "without one. A model only adds notes to file jobs.", "guide"))
        row = QHBoxLayout()
        row.setSpacing(7)
        self.model_box = QComboBox()
        self.model_box.setPlaceholderText("No model selected")
        self.model_box.setCurrentIndex(-1)
        self.model_box.currentTextChanged.connect(self._pick_model)
        row.addWidget(self.model_box, 1)
        find = QPushButton("Find models on this computer")
        find.clicked.connect(self.refresh_models)
        row.addWidget(find)
        inner.addLayout(row)
        self.model_status_label = _text("", "guide")
        inner.addWidget(self.model_status_label)
        lay.addWidget(frame)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Backup", "cardTitle"))
        self.backup_label = _text(
            "One file with the database and saved data. Not encrypted. "
            "Restoring asks first.", "guide")
        inner.addWidget(self.backup_label)
        row = QHBoxLayout()
        row.setSpacing(7)
        self.backup_btn = QPushButton("Back up…")
        self.backup_btn.clicked.connect(lambda: self._backup())
        self.restore_btn = QPushButton("Restore…")
        self.restore_btn.clicked.connect(lambda: self._restore())
        row.addWidget(self.backup_btn)
        row.addWidget(self.restore_btn)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

        if IS_WINDOWS:
            self._real_money_card(lay)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Stop", "cardTitle"))
        self.stop_label = _text("", "guide")
        inner.addWidget(self.stop_label)
        row = QHBoxLayout()
        self.settings_stop_btn = QPushButton("Emergency Stop")
        self.settings_stop_btn.setObjectName("stopButton")
        self.settings_stop_btn.clicked.connect(self._stop_button)
        row.addWidget(self.settings_stop_btn)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Start fresh", "cardTitle"))
        self.reset_label = _text(
            "Hard reset wipes the whole book — every trade, proof "
            "record and learned setting — and starts again with "
            "$%s fake money, like the first day. The book you "
            "have now is archived first, in the backups folder, "
            "and the archive is checked before anything is "
            "wiped. A fresh build also starts fresh on its own: "
            "the first time a new version runs, the old book is "
            "archived the same way and a fresh one begins."
            % format(Farm.FRESH_START_AMOUNT, ","),
            "guide")
        inner.addWidget(self.reset_label)
        row = QHBoxLayout()
        self.reset_btn = QPushButton("Hard reset…")
        self.reset_btn.clicked.connect(self._hard_reset)
        row.addWidget(self.reset_btn)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

        row = QHBoxLayout()
        details = QPushButton("Repair information")
        details.clicked.connect(self._show_details)
        row.addWidget(details)
        row.addWidget(_text(
            "Only for fixing DUBHUB if something breaks. "
            "DUBHUB, not a decision for you.", "hint"), 1)
        lay.addLayout(row)
        lay.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Always visible: the Stop card below the fold must never
        # look cut off with no way down.
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        scroll.setWidget(page)
        self.settings_scroll = scroll
        return scroll

    def _refresh_settings(self):
        state = self.state
        self.amount_label.setText(
            "Fake money: started with %s, worth %s now."
            % (_money(state.get("started")), _money(state.get("worth")))
            if state.get("setup") else
            "Fake money is not started yet — pick an amount on Home.")
        self.stop_label.setText(
            "Emergency Stop is ON. No new trades or work; open trades "
            "stay watched and sell by their own plan."
            if state.get("stopped") else
            "Emergency Stop is off. It blocks new trades and new work "
            "only — it never dumps a trade you already have.")
        self.settings_stop_btn.setText(
            "Resume" if state.get("stopped") else "Emergency Stop")
        from .plan_controls import current_strategy
        current = current_strategy(self.farm)
        if not getattr(self, "_lanes_dirty", False):
            for key, box in getattr(self, "lane_boxes", {}).items():
                box.blockSignals(True); box.setChecked(bool(current.get(key))); box.blockSignals(False)
        note = self.farm.get_setting("watcher_first_run_note", "")
        self.watcher_label.setText(
            self._watcher_text or note
            or "Keeps checking with this window closed.")
        if IS_WINDOWS:
            self._refresh_real_card()


    # -- Real money (Windows build only) ------------------------------
    # Everything in this section is reachable only when IS_WINDOWS;
    # the Linux build never shows it and realmode refuses to change
    # state anywhere else anyway. Keys go straight into the DPAPI
    # vault (keyvault) -- the window never writes them anywhere else
    # and never displays a secret back.

    def _real_money_card(self, lay):
        frame, inner = _card(margins=(14, 6, 14, 7))
        inner.addWidget(_text("Real money (Windows)", "cardTitle"))
        inner.addWidget(_text(
            "Paper is how DUBHUB starts and how it stays until you "
            "flip the Paper / Real switch at the top of the app. "
            "Real mode runs the same screens and the same swarm; "
            "only the orders are real -- and the whole app changes "
            "color so the mode is never in doubt. Keys are stored "
            "on this PC only, in Windows protected storage -- "
            "never in the database, never in a log.", "guide"))
        self.real_status = _text("", "plainText")
        inner.addWidget(self.real_status)
        row = QHBoxLayout()
        row.setSpacing(7)
        key_btn = QPushButton("Add or replace a venue key\u2026")
        key_btn.clicked.connect(self._real_key_dialog)
        row.addWidget(key_btn)
        balances_btn = QPushButton("See real balances")
        balances_btn.clicked.connect(self._real_show_balances)
        row.addWidget(balances_btn)
        stop_real = QPushButton("Stop all real lanes")
        stop_real.setObjectName("stopButton")
        stop_real.clicked.connect(self._real_stop_all)
        row.addWidget(stop_real)
        row.addStretch()
        inner.addLayout(row)
        lay.addWidget(frame)

    def _refresh_real_card(self):
        label = getattr(self, "real_status", None)
        if label is None:
            return
        from . import keyvault, realmode
        state = realmode.mode_state(self.data)
        lines = []
        for lane in realmode.LANES:
            row = state["lanes"][lane]
            lines.append("%s: %s" % (
                lane, "REAL" if row["enabled"] else "PAPER"))
        saved = keyvault.venues_saved(self.data)
        lines.append("Keys saved on this PC: %s"
                     % (", ".join(saved) if saved else "none"))
        if state["halted"]:
            lines.append("Real money is HALTED -- no real orders.")
        label.setText("\n".join(lines))

    def _sync_real_mode_ui(self):
        """Make the whole window match the real ledger's mode: the
        top switch position, the banner, and the app-wide theme.
        Paper = the normal theme; Real = the same app shifted red
        with REAL MONEY on screen. Called on every refresh, so a
        mode left on (or a halt set by the watcher) shows itself."""
        banner = getattr(self, "real_banner", None)
        if banner is None:
            return
        try:
            from . import realmode
            mark = realmode.marker(self.data)
        except Exception:
            mark = None
        real = mark is not None
        switch = getattr(self, "mode_switch", None)
        if switch is not None:
            switch.blockSignals(True)
            switch.setChecked(real)
            switch.setText("REAL MONEY" if real else "PAPER")
            switch.blockSignals(False)
        if real != getattr(self, "_real_theme", False):
            self._real_theme = real
            app = QApplication.instance()
            if app is not None:
                app.setStyleSheet(stylesheet(real))
            self.update()
        if not real:
            banner.setVisible(False)
            self.top_note.setText("fake money only")
            return
        banner.setText("\u26a0 %s -- %s" % (mark["text"], mark["detail"]))
        banner.setVisible(True)
        self.top_note.setText("REAL MONEY is on -- see the banner")

    # Backwards-compatible name: refresh paths call this.
    _sync_real_banner = _sync_real_mode_ui

    def _on_mode_switch(self, on):
        """The top Paper/Real switch was flipped. One click: the
        ledger flips every lane, then the whole window follows."""
        from . import realmode
        try:
            realmode.set_app_mode(self.data, bool(on))
        except Exception as exc:
            self._say("Real money", str(exc))
        self._refresh_real_card()
        self._sync_real_mode_ui()

    def _real_key_dialog(self):
        from . import keyvault, realexec
        venues = ("kalshi", "polymarket", "kraken", "binanceus",
                  "bitstamp", "gemini", "coinbase")
        venue, ok = QInputDialog.getItem(
            self, "Venue key", "Which venue is this key for?",
            list(venues), 0, False)
        if not ok:
            return
        self._say("Trade-only key", realexec.VENUE_KEY_HELP[venue])
        public_id, ok = QInputDialog.getText(
            self, "%s key" % venue,
            "Public id (Kalshi key id / API key / Coinbase key name "
            "/ wallet address label):")
        if not ok or not public_id.strip():
            return
        secret, ok = QInputDialog.getText(
            self, "%s secret" % venue,
            "Secret (private key / API secret). It is stored only in "
            "Windows protected storage on this PC:",
            QLineEdit.Password)
        if not ok or not secret:
            return
        try:
            keyvault.put(self.data, venue, public_id.strip(),
                         secret.encode())
            okk, msg = realexec.check_key_permissions(self.data, venue)
        except Exception as exc:
            self._say("Venue key", str(exc))
            return
        if not okk:
            try:
                keyvault.delete(self.data, venue)
            except Exception:
                pass
            self._say("Venue key refused", msg)
            return
        self._say("Venue key saved",
                  "Saved for %s on this PC only. %s" % (venue, msg))
        self._refresh_real_card()

    def _real_show_balances(self):
        from . import realexec
        try:
            balances = realexec.real_balances(self.data)
        except Exception as exc:
            self._say("Real balances", str(exc))
            return
        if not balances:
            self._say("Real balances",
                      "No venue keys are saved on this PC yet.")
            return
        lines = []
        for venue, rows in balances.items():
            lines.append("%s: %s" % (venue, rows))
        self._say("Real balances (from the venues)", "\n".join(lines))

    def _real_stop_all(self):
        from . import realexec
        if QMessageBox.question(
                self, "Stop all real lanes?",
                "Halt real money and cancel every open real order "
                "the venues allow cancelling? Positions are not "
                "dumped.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            summary = realexec.stop_all_real(self.data)
        except Exception as exc:
            self._say("Stop all real lanes", str(exc))
            return
        self._say("Stop all real lanes",
                  "Real money is halted. %d open order(s) canceled, "
                  "%d could not be canceled."
                  % (len(summary["canceled"]), len(summary["failed"])))
        self._refresh_real_card()
        self._sync_real_banner()

    def _show_today(self):
        from .daily_report import daily_report
        report = daily_report(self.farm)
        dialog = QDialog(self)
        dialog.setWindowTitle("Today")
        dialog.resize(820, 620)
        lay = QVBoxLayout(dialog)
        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setPlainText(report["text"])
        lay.addWidget(box, 1)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        lay.addWidget(close)
        self.today_dialog = dialog
        dialog.show()
        return dialog

    def _show_details(self):
        state = self.state
        counts = state.get("counts") or {}
        lines = [
            "DUBHUB %s" % VERSION,
            "Data folder: %s" % self.data,
            "Times: this computer (%s)" % timezone_name(),
            "State source: %s" % state.get("source"),
            ram_status().get("text", ""),
            "",
            "Counts: " + ", ".join("%s %s" % (k, v)
                                   for k, v in sorted(counts.items())),
            "No-change memory notes kept in the record: %s"
            % state.get("no_change_notes", 0),
            "",
            "Lanes:",
        ]
        for lane in state.get("lanes") or []:
            lines.append("· %s — %s — %s" % (
                lane["label"],
                format_time(lane.get("last_ts"), with_date=True)
                if lane.get("last_ts") else "never checked",
                lane.get("line") or ""))
        lines += ["", "Learning: " + str(state.get("learning") or ""),
                  "Screen refresh: " + ", ".join(
                      "%s %.0f ms" % (k, v * 1000)
                      for k, v in sorted(self.refresh_timings.items())),
                  "",
                  "Fake money only. No account, no keys, no real order, "
                  "and no profit is proven."]
        dialog = QDialog(self)
        dialog.setWindowTitle("DUBHUB details")
        dialog.resize(720, 520)
        lay = QVBoxLayout(dialog)
        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setPlainText("\n".join(lines))
        lay.addWidget(box, 1)
        row = QHBoxLayout()
        open_btn = QPushButton("Open data folder")
        open_btn.clicked.connect(lambda: _open_path(self.data))
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        row.addWidget(open_btn)
        row.addStretch()
        row.addWidget(close)
        lay.addLayout(row)
        self.details_dialog = dialog
        dialog.exec()

    # -- refresh -------------------------------------------------------------

    def refresh_all(self, full=False):
        """Re-read saved state and repaint the visible screen.

        Bounded queries only — no screen walks every saved row, so a
        refresh is milliseconds, not seconds.
        """
        started = time.monotonic()
        self.state = load_state(self.farm)
        self.last_refresh_ts = self.state.get("snapshot_ts") or time.time()
        self.next_refresh_ts = self.last_refresh_ts + AUTO_REFRESH_SECONDS
        self._apply_state()
        self.refresh_timings[self.screen_name] = time.monotonic() - started
        return self.state

    def _apply_state(self):
        stopped = bool(self.state.get("stopped"))
        self.stop_btn.setText("Resume" if stopped else "Emergency Stop")
        for key, button in self.nav_buttons.items():
            button.setChecked(key == self.screen_name)
        # One snapshot, every screen: no page can keep old money
        # or counts while another page moves.
        self._refresh_home()
        self._refresh_trades()
        self._refresh_accounts()
        self._refresh_learning()
        self._refresh_work()
        self._refresh_settings()
        # The phone gets this exact snapshot, after the PC painted
        # it -- never its own database or market read.
        try:
            self.phone_deck.set_snapshot(self.state)
        except Exception:
            self.log.exception("phone snapshot push failed")

    def _refresh_now(self):
        """Refresh button: re-read everything saved, right now,
        one snapshot for every screen. No market request is made;
        the lanes keep their own paced checks."""
        self.refresh_all()
        self.refresh_timer.start(AUTO_REFRESH_SECONDS * 1000)
        return self.state

    def _refresh_in_background(self):
        if self._state_thread is not None and self._state_thread.isRunning():
            return False
        started = time.monotonic()

        def done(state):
            if isinstance(state, dict) and "lanes" in state:
                self.state = state
                self.last_refresh_ts = state.get("snapshot_ts") \
                    or time.time()
                self.next_refresh_ts = self.last_refresh_ts \
                    + AUTO_REFRESH_SECONDS
                self._apply_state()
                self.refresh_timings[self.screen_name] = \
                    time.monotonic() - started
        self._state_thread = _WorkThread(self, lambda: load_state(self.farm))
        self._state_thread.done.connect(done)
        self._state_thread.start()
        return True

    # -- first run, amount, stop ---------------------------------------------

    def _start_fake_money(self, amount=None, vault_pct=None):
        if amount is None:
            try:
                amount = float(self.first_amount.text().strip()
                               .replace("$", "").replace(",", ""))
            except ValueError:
                amount = 0
        if not math.isfinite(amount) or not 0 < amount <= 1000000:
            self.first_run_error.setText(
                "Nothing started. Type a fake-money amount above 0, "
                "example 250, or click one of the amount buttons.")
            self.first_run_error.show()
            self.first_amount.setFocus()
            return False
        # No set-aside percent is asked here: start_fake_money
        # sets Joshua's 75% automatically, exactly as on his
        # Linux PC. An explicit vault_pct from a caller is passed
        # through unchanged.
        result = start_fake_money(self.farm, amount,
                                  start_watcher=False,
                                  vault_pct=vault_pct)
        if not result.get("ok"):
            return False            # already set up; never overwrite
        self.farm.set_setting("watcher_first_run_note",
                              self._turn_watcher_on_plain())
        self.refresh_all()
        self._start_recording()
        self.refresh_all()
        return True

    def _change_amount(self):
        try:
            amount = float(self.amount_box.text().strip()
                           .replace("$", "").replace(",", ""))
        except ValueError:
            amount = 0
        if not math.isfinite(amount) or not 0 < amount <= 1000000:
            self._say("Fake amount", plain_error(
                "That is not an amount above 0.",
                "Nothing changed.", "Type a number like 1000."))
            return False
        current = float(self.state.get("started") or 0)
        delta = amount - current
        action = ("Add %s fake money" % _money(delta) if delta > 0
                  else "Take out %s fake money" % _money(-delta)
                  if delta < 0 else "Keep the same fake amount")
        if QMessageBox.question(
                self, "Change fake amount?",
                "%s?\n\nTotal put in would be %s. This is written "
                "down as money added or taken out; finished and open "
                "trades stay exactly as they are."
                % (action, _money(amount)),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        result = change_fake_amount(self.farm, amount)
        if not result.get("ok"):
            self._say("Fake amount", result.get("reason") or
                      "Nothing changed.")
            return False
        self.amount_box.clear()
        self.refresh_all()
        return True

    def _stop_button(self):
        if self.state.get("stopped"):
            return self._resume_all()
        return self._stop_everything()

    def _stop_everything(self, show=True):
        try:
            fn = getattr(self.farm, "stop_all", None)
            fn() if callable(fn) else self.farm.set_setting(
                "farm_stopped", "1")
        except Exception as exc:
            self._say("Emergency Stop",
                      "That did not stop: %s. Nothing was changed." % exc)
            return False
        if IS_WINDOWS:
            try:
                from . import realmode, realexec
                if realmode.any_real(self.data):
                    realexec.stop_all_real(self.data)
            except Exception:
                pass
        self.refresh_all()
        self._sync_recording()
        if show:
            self.chat_result.setText(
                "Emergency Stop is on. No new trades or work. Trades "
                "already open stay watched and sell by their own plan. "
                "Press Resume when new work may start again.")
        return True

    def _resume_all(self, ask=True):
        if ask and QMessageBox.question(
                self, "Resume?",
                "Let new trades and new work start again?\n\nCancelled "
                "entries stay cancelled.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        try:
            fn = getattr(self.farm, "resume_all", None)
            fn() if callable(fn) else self.farm.set_setting(
                "farm_stopped", "0")
        except Exception as exc:
            self._say("Resume", "That did not resume: %s. The stop is "
                                "still on." % exc)
            return False
        self.refresh_all()
        self._sync_recording()
        return True

    def _hard_reset(self):
        """The Hard Reset control: one plain confirm, then the
        farm archives the book, wipes it and starts fresh. The
        watcher is stopped first and put back the way it was, so
        nothing writes to the book while it is being replaced."""
        if any(t is not None and t.isRunning() for t in (
                self.trade_thread, self.job_thread,
                getattr(self, "_backup_thread", None),
                getattr(self, "_reset_thread", None))):
            self._say("Hard reset", "Work is running now, so the "
                                    "reset waited. Try again when "
                                    "it finishes.")
            return False
        if QMessageBox.question(
                self, "Start completely fresh?",
                "Wipe the whole book and start again with $%s "
                "fake money?\n\nEvery trade, proof record and "
                "learned setting in the current book goes. The "
                "book is archived first — a checked copy in the "
                "backups folder — before anything is wiped."
                % format(Farm.FRESH_START_AMOUNT, ","),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        module = self._watcher()
        was_running = False
        if module is not None:
            try:
                was_running = bool(
                    module.watcher_status(self.data).get("running"))
            except Exception:
                was_running = False
        if was_running:
            self._set_watcher(False)

        def done(result):
            self._reset_thread = None
            if was_running:
                self._set_watcher(True)
            if not isinstance(result, dict) \
                    or not result.get("ok"):
                self._say("Hard reset",
                          (result or {}).get("error")
                          or "The reset did not finish, and "
                             "nothing was wiped unless its "
                             "archive checked out first.")
                self.refresh_all()
                return
            self._say("Hard reset", result["text"])
            self.refresh_all()

        self._reset_thread = _WorkThread(
            self, lambda: self.farm.hard_reset("button"))
        self._reset_thread.done.connect(done)
        self._reset_thread.start()
        return True

    # -- approvals and the one trade decision --------------------------------

    def _approve(self, approval_id, ask=True):
        row = self.farm.one("SELECT * FROM approvals WHERE id=?",
                            (approval_id,))
        if not row or row["status"] != "waiting":
            self.refresh_all()
            return False
        if row["kind"] == "shell" and ask and QMessageBox.question(
                self, "Run this exact command?",
                approval_confirmation(self.farm, approval_id,
                                      self.source()).get("text")
                or row["payload"],
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        result = approve(self.farm, approval_id, self.source(),
                         self.output(),
                         confirmed=bool(ask and row["kind"] == "shell"))
        self.refresh_all()
        if isinstance(result, dict) and result.get("status") == "waiting" \
                and result.get("result"):
            self._say("Not approved", _clean(result["result"], 400))
            return False
        return True

    def _reject(self, approval_id):
        reject_approval(self.farm, approval_id)
        self.refresh_all()
        return True

    def _kill_trade(self, trade, button=None, ask=True):
        """One exact trade, ended only on this confirmed click."""
        if ask and QMessageBox.question(
                self, "Kill this exact trade?",
                "Kill %s (%s — %s) now?\n\nOnly this trade ends. Every "
                "other trade stays as it is."
                % (trade["label"], trade["lane_label"], trade["detail"]),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        try:
            result = self.farm.trading.kill_trade_by_joshua(
                trade["key"], by_joshua=True)
        except Exception as exc:
            self._say("Kill this trade",
                      "That did not kill it: %s. It stays watched." % exc)
            return False
        text = _result_text(result, "%s is ended." % trade["label"])
        self._say("Kill this trade", text)
        self.refresh_all()
        return bool(isinstance(result, dict) and result.get("ok"))

    # -- the one coordinator chat box -----------------------------------------

    def source(self):
        return self.farm.get_setting("source", "")

    def output(self):
        return self.farm.get_setting(
            "output", str(Path.home() / "DUBHUB Output"))

    def model(self):
        box = getattr(self, "model_box", None)
        if box is not None and box.currentIndex() >= 0:
            return box.currentText()
        # The recorded choice stands until he picks another one;
        # an unopened Settings combo must never wipe it.
        return self.farm.get_setting("coord_model") or ""

    def _pick_model(self, name):
        """Picking a model in Settings saves it at once and says
        so.  Only models actually installed are ever listed."""
        name = (name or "").strip()
        if not name:
            return
        status = hive_coordinator(self.farm).choose_model(name)
        if hasattr(self, "model_status_label"):
            self.model_status_label.setText(
                "Model set: %s. Coordinator answers and learning "
                "notes now use it." % name
                if status.get("chosen") == name else status["text"])

    def _refresh_model_card(self):
        """Populate the model picker from the coordinator's own
        status (one short-timeout local check): only models
        actually installed are listed, and the recorded choice is
        shown picked.  Nothing is fetched twice, nothing blocks
        the screen."""
        if not hasattr(self, "model_box"):
            return
        status = hive_coordinator(self.farm).model_status()
        names = status.get("available") or []
        if names and self.model_box.count() == 0:
            self.model_box.blockSignals(True)
            self.model_box.addItems(names)
            chosen = status.get("chosen") or ""
            self.model_box.setCurrentIndex(
                names.index(chosen) if chosen in names else -1)
            self.model_box.blockSignals(False)
        label = getattr(self, "model_status_label", None)
        if label is not None and not label.text().startswith("Model set:"):
            label.setText(status["text"])

    def pick_folder(self, key):
        folder = QFileDialog.getExistingDirectory(self, "Pick a folder")
        if folder:
            self.farm.set_setting(key, folder)
            self.refresh_all()
        return folder

    def refresh_models(self):
        picked = self.model()
        try:
            models = OllamaClient(self.farm.get_setting(
                "ollama_base", self.farm.get_setting("ollama_url", "http://127.0.0.1:11434"))).list_models()
        except OllamaError as exc:
            self._say("Local models", plain_error(
                exc, "No model was picked.",
                "Keep working with no model, or start the local model "
                "program and try again."))
            return []
        self.model_box.clear()
        self.model_box.addItems(models)
        self.model_box.setCurrentIndex(
            models.index(picked) if picked in models else -1)
        label = getattr(self, "model_status_label", None)
        if label is not None:
            label.setText(hive_coordinator(self.farm)
                          .model_status()["text"])
        return models

    def _answer_question(self, request):
        """Read-only, from the state already on screen. Never trades."""
        state = self.state or load_state(self.farm)
        low = request.lower()
        trades = state.get("open_trades") or []
        counts = state.get("counts") or {}
        if any(w in low for w in ("trade", "open", "bought", "holding")):
            if not trades:
                last = (state.get("refused") or [{}])[0]
                return ("No open trades — the hive is looking. %s checked, "
                        "%s passed on, %s could not buy. Last check: %s"
                        % (counts.get("judged", 0), counts.get("refused", 0),
                           counts.get("could_not_buy", 0),
                           last.get("why") or "none saved yet"))
            return " · ".join(
                "%s (%s) waiting to buy, $0 bought yet, %s set aside"
                % (t["label"], t["lane_label"],
                   _money(t.get("waiting") or t["cost"]))
                if t.get("state") == "pending" else
                "%s (%s) %s in, %s %s. %s"
                % (t["label"], t["lane_label"], _money(t["cost"]),
                   value_label(t).lower(), _money(trade_value(t)),
                   valuation_words(t)) for t in trades)
        if any(w in low for w in ("los", "win", "profit", "made",
                                  "money", "worth", "cash", "doing")):
            if state.get("reconciliation_problem"):
                return "Broken: " + str(state["reconciliation_problem"])
            return ("Fake money is worth %s: %s cash + %s waiting + "
                    "%s in a trade, still yours + %s set aside from "
                    "wins. Finished trades %s after fees from %s. "
                    "No profit is proven."
                    % (_money(state.get("worth")), _money(state.get("cash")),
                       _money(state.get("waiting")),
                       _money(state.get("in_trades")),
                       _money(state.get("vault")),
                       _result_words(state.get("finished")),
                       plural(int(counts.get("finished") or 0), "trade")))
        if any(w in low for w in ("learn", "dream")):
            return state.get("learning") or "No learning note yet."
        if any(w in low for w in ("job", "work", "file", "template")):
            jobs = state.get("jobs") or []
            return ("%s saved. Newest: %s — %s"
                    % (plural(len(jobs), "file job"), jobs[0]["title"],
                       jobs[0]["status"]) if jobs else
                    "No file job yet. Pick a work folder on Work, then "
                    "tell me the job here.")
        lanes = " · ".join("%s %s" % (l["label"], l.get("when")
                                      or "not checked yet")
                           for l in state.get("lanes") or [])
        return "%s %s" % (state.get("running_text") or "", lanes)

    def send(self):
        request = self.input.toPlainText().strip()
        if not request:
            self.chat_result.setText(
                "Type a question or a job first, then press Enter.")
            return False
        self.input.clear()
        return self._submit_request(request)

    def _chat(self, request, response):
        if "I do not know how to do that one" in str(response):
            response = ("I don't know how to do that one yet, so "
                        "nothing changed. From here I can: answer a "
                        "question, 'unpause set aside', 'pause set "
                        "aside', 'set aside 10%', 'stop', 'resume', "
                        "or 'backup'.")
        self.chat_result.setText("You asked: %s\nDUBHUB: %s"
                                 % (_clean(request, 140), _clean(response, 520)))

    def _set_aside_command(self, request):
        """A settings job from the coordinator box: pause, resume
        or re-percent set-aside sweeps, done now and confirmed in
        plain words.  It changes a setting only -- never a trade."""
        from .money import vault_status
        low = request.lower()
        farm = self.farm
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", low)
        if pct_match:
            pct = float(pct_match.group(1))
            if not 0 <= pct <= 100:
                self._chat(request, "That percent is outside 0 to "
                           "100, so nothing changed.")
                return False
            farm.set_setting("dyn_vault_pct", "%g" % pct)
            farm.set_setting("vault_pct_chosen", "1")
            farm.set_setting("vault_pct_origin", "joshua")
            answer = "Done. " + vault_status(farm)["plain"]
        elif any(w in low for w in ("unpause", "resume", "turn on",
                                    "switch on", "start")):
            if not farm.get_setting("dyn_vault_pct"):
                # No percent on record: the percent in force is
                # Joshua's 75%, recorded as his -- never an
                # invented 25% "assistant's default".
                farm.set_setting("dyn_vault_pct",
                                 "%g" % JOSHUA_VAULT_PCT)
                farm.set_setting("vault_pct_origin", "joshua")
            farm.set_setting("vault_pct_chosen", "1")
            answer = "Done. " + vault_status(farm)["plain"]
        elif any(w in low for w in ("pause", "turn off", "switch off",
                                    "stop")):
            farm.set_setting("vault_pct_chosen", "")
            answer = "Done. " + vault_status(farm)["plain"]
        else:
            answer = ("Say it one of these ways: 'unpause set "
                      "aside', 'pause set aside', or 'set aside "
                      "10%'. Nothing changed.")
            self._chat(request, answer)
            return False
        self._chat(request, answer)
        self.refresh_all()
        return True

    def _submit_request(self, request):
        kind = classify_request(request)
        if kind == "read_only":
            try:
                answer = hive_coordinator(self.farm).answer_question(
                    request)
            except Exception:
                answer = ""
            self._chat(request, _clean(answer, 600) if answer else self._answer_question(request))
            return True
        if kind == "stop":
            return self._stop_everything()
        if kind == "resume":
            return self._resume_all()
        if kind == "setting":
            return self._set_aside_command(request)
        if kind == "backup":
            return self._backup()
        if kind == "restore":
            return self._restore()
        if self.state.get("stopped"):
            self._chat(request,
                "Emergency Stop is on, so no new job started. Press "
                "Resume first if new work may start.")
            return False
        if kind == "action" and not self.source() and any(
                w in request.lower() for w in (
                    "folder", "template", "pack", "catalog",
                    "duplicate", "organise", "organize", "search")):
            self._chat(request,
                "Pick the folder to read first — originals are copied, "
                "never moved.")
            if not self.pick_folder("source"):
                return False
        if self.job_thread is not None and self.job_thread.isRunning():
            self._chat(request, "Still working on the last job.")
            return False
        self._chat(request, "Working on it — the Work screen shows "
                                 "the job and its files.")
        self.send_btn.setEnabled(False)

        def work():
            return self._run_job(request)

        def done(result):
            self.send_btn.setEnabled(True)
            if isinstance(result, dict) and result.get("error"):
                self._chat(request, plain_error(
                    result["error"], "Saved work stays saved.",
                    "Check the picked folders on Work and try again."))
            else:
                self._chat(request, _result_text(
                    result, "Done. The Work screen has the files."))
            self.refresh_all()
        self.job_thread = _WorkThread(self, work)
        self.job_thread.done.connect(done)
        self.job_thread.start()
        return True

    def _run_job(self, request):
        """The one coordinator does the real job, worker by worker."""
        self.farm.set_setting("coord_model", self.model())
        result = hive_coordinator(self.farm).submit_job(
            request, folder=self.source() or None,
            output_dir=self.output())
        if isinstance(result, dict) and result.get("kind") == "answer":
            return {"text": result.get("text") or ""}
        if isinstance(result, dict):
            text = result.get("result") or result.get("needs") or \
                result.get("text") or ""
            return dict(result, text=text or
                        "Done. The Work screen has the files.")
        return result


    # -- watcher and backup ---------------------------------------------------

    def _watcher(self):
        try:
            from . import watcher
            return watcher
        except Exception:
            return None

    def _turn_watcher_on_plain(self):
        try:
            result = self._watcher().set_watcher(self.farm, True)
        except Exception as exc:
            result = {"ok": False, "text": str(exc)}
        if isinstance(result, dict) and result.get("ok") is not False \
                and (result.get("running") or result.get("enabled")):
            return ("Background watcher: ON. It keeps checking with "
                    "this window closed.")
        why = (result.get("text") or result.get("error") or ""
               if isinstance(result, dict) else "")
        return ("Background watcher could NOT turn on, so keep this "
                "window open — everything else is running. %s Settings "
                "has a button to try again." % why).strip()

    def _set_watcher(self, on):
        module = self._watcher()
        if module is None:
            self._say("Background watcher", "The watcher is not built "
                                             "yet. Nothing changed.")
            return False
        try:
            if on and callable(getattr(module, "install_watcher", None)):
                _call_optional(module.install_watcher,
                               {0: (), 1: (self.farm,)})
            result = _call_optional(module.set_watcher,
                                    {1: (on,), 2: (self.farm, on)})
        except Exception as exc:
            self._say("Background watcher",
                      "That did not switch it: %s" % exc)
            return False
        if isinstance(result, dict) and result.get("ok") is False:
            self._say("Background watcher", plain_error(
                result.get("error") or result.get("text"),
                "The watcher choice may not have changed.",
                "Read the watcher line here, then try once more."))
            return False
        self._watcher_text = (
            "Background watcher: ON. It keeps checking with this "
            "window closed." if on else
            "Background watcher: off. Checking runs only while this "
            "window is open.")
        self.refresh_all()
        return True

    def _backup(self, path=None):
        fn = getattr(self.farm, "backup_to", None)
        if not callable(fn):
            self._say("Backup", "Backup is not built yet. Nothing was "
                                "written.")
            return False
        from_dialog = not path
        if not path:
            path, _filter = QFileDialog.getSaveFileName(
                self, "Back up to which file?", "",
                "DUBHUB backup (*.zip);;All files (*.*)")
        if not path:
            return False
        if from_dialog:
            self.backup_btn.setEnabled(False)
            self.backup_label.setText(
                "Backing up now. The window stays usable.")
            thread = _WorkThread(self, lambda: {"ok": bool(fn(path))})
            self._backup_thread = thread
            def finished(result):
                self.backup_btn.setEnabled(True)
                if result.get("error"):
                    self.backup_label.setText(
                        "Backup did not finish: " + result["error"])
                else:
                    self.farm.set_setting("ui_last_backup",
                                          str(time.time()))
                    self.backup_label.setText(
                        "Backup finished %s: %s. Not encrypted."
                        % (format_time(time.time()), _short_path(path)))
            thread.done.connect(finished)
            thread.start()
            return True
        try:
            fn(path)
        except Exception as exc:
            self._say("Backup", plain_error(
                exc, "Your saved data is untouched.",
                "Pick another folder and try again."))
            return False
        self.farm.set_setting("ui_last_backup", str(time.time()))
        self.backup_label.setText(
            "Backup finished %s: %s. Not encrypted."
            % (format_time(time.time()), _short_path(path)))
        self.chat_result.setText("Backup finished: %s" % _short_path(path))
        return True

    def _restore(self, path=None, ask=True):
        fn = getattr(self.farm, "restore_from", None)
        if not callable(fn):
            self._say("Restore", "Restore is not built yet. Nothing "
                                 "was changed.")
            return False
        if not path:
            path, _filter = QFileDialog.getOpenFileName(
                self, "Restore from which file?", "",
                "DUBHUB backup (*.zip);;All files (*.*)")
        if not path:
            return False
        if ask and QMessageBox.question(
                self, "Restore this exact file?",
                "Restore from %s?\n\nThis can replace what is saved now, "
                "and DUBHUB comes back with Emergency Stop on. If you "
                "are not sure, press No." % path,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return False
        if any(t is not None and t.isRunning() for t in (
                self.trade_thread, self.job_thread,
                getattr(self, "_backup_thread", None))):
            self._say("Restore", "Work is running now, so restore "
                                 "waited. Try again when it finishes.")
            return False
        try:
            result = fn(path)
        except Exception as exc:
            self._say("Restore", "That restore did not finish: %s" % exc)
            return False
        self.refresh_all()
        self._sync_recording()
        self.backup_label.setText(_result_text(
            result, "Restored from %s." % _short_path(path)))
        return True

    # -- the minute checks, always off the window thread ---------------------

    def _trade_background(self, fn, label=""):
        if self.trade_thread is not None and self.trade_thread.isRunning():
            return False

        def work():
            try:
                return {"text": str(fn(None) or "")}
            except Exception as exc:
                self.log.exception("minute check")
                return {"text": plain_error(
                    exc, "Saved work stays saved, and nothing real was "
                    "traded.", "The next minute check tries again.")}

        def done(result):
            self._refresh_in_background()
            self._sync_recording()
            if getattr(self, "_poll_missed", False):
                QTimer.singleShot(300, self._poll_if_missed)
        self.trade_thread = _WorkThread(self, work)
        self.trade_thread.done.connect(done)
        self.trade_thread.start()
        return True

    def _sync_recording(self):
        """The minute timer always runs; one lane off or paused never
        shuts down the rest."""
        if not self.trade_timer.isActive():
            self.trade_timer.start(POLL_SECONDS * 1000)

    def _records_due_work(self):
        if self.farm.trading.is_stopped():
            return ""
        self.farm.swarm.submit("records_due")
        out = self.farm.swarm.run_next(kinds={"records_due"})
        return str((out or {}).get("summary") or "")

    def _run_swarm_background(self):
        if self.swarm_thread is not None and self.swarm_thread.isRunning():
            return False
        if self.trade_thread is not None and self.trade_thread.isRunning():
            self.swarm_first_timer.start(2 * 60 * 1000)
            return False
        self.swarm_thread = _WorkThread(self, self._records_due_work)
        self.swarm_thread.done.connect(
            lambda _r: self._refresh_in_background())
        self.swarm_thread.start()
        return True

    def _watcher_is_the_worker(self):
        """One owner per cycle (v2.4.2 merge, XP stall evidence):
        while a live watcher's heartbeat is fresh, it runs the
        farm's cycles and this window only re-reads the record it
        leaves -- the window and the watcher used to claim the
        same minute-cycles from each other and work the same
        database twice on one disk. Any doubt (no watcher module,
        no heartbeat, a read problem) means the watcher is not
        the owner and the window keeps its standalone behaviour."""
        try:
            from .watcher import watcher_owns_cycles
            return bool(watcher_owns_cycles(self.farm))
        except Exception:
            return False

    def _poll_trading(self):
        if self._watcher_is_the_worker():
            self._refresh_in_background()
            return

        def work(_progress=None):
            started = time.monotonic()
            try:
                from .architecture import coordinator_cycle
                coordinator_cycle(self.farm)
            except Exception:
                pass
            result = self.farm.trading.recording_poll()
            if not getattr(result, "skipped", ""):
                polymarket_between_polls(
                    self.farm,
                    POLL_SECONDS - (time.monotonic() - started))
                history_between_polls(
                    self.farm,
                    POLL_SECONDS - (time.monotonic() - started))
                # Maker simulation + cross-platform scan ride
                # the same between-polls discipline (saved data
                # only, plus the hourly public PredictIt read):
                # whichever driver wins the minute's claim runs
                # them, so they run exactly once a minute.
                phase2_between_polls(
                    self.farm,
                    POLL_SECONDS - (time.monotonic() - started))
            return ("Feed problems: " + "; ".join(result.errors)
                    ) if getattr(result, "errors", None) else ""
        if not self._trade_background(work, "Minute check"):
            self._poll_missed = True

    def _poll_open_trades(self):
        if self._watcher_is_the_worker():
            # The watcher's cycle already polls open trades; the
            # window's 20-second copy was the second worker.
            return
        if self.trade_thread is not None and self.trade_thread.isRunning():
            return

        def work(_progress=None):
            self.farm.trading.open_trade_poll()
            return ""
        self._trade_background(work, "Checking open trades")

    def _poll_if_missed(self):
        if not getattr(self, "_poll_missed", False):
            return
        if self.trade_thread is not None and self.trade_thread.isRunning():
            QTimer.singleShot(300, self._poll_if_missed)
            return
        self._poll_missed = False
        if self.trade_timer.isActive():
            self._poll_trading()

    def _start_recording(self):
        self.farm.set_setting("trading_recording", "1")
        self._sync_recording()
        self._poll_trading()

    # -- phone deck -----------------------------------------------------

    def _phone_control(self, name, *args):
        """A phone control, run on the window thread like a click."""
        if threading.current_thread() is threading.main_thread():
            return self._do_phone_control(name, *args)
        holder = {"name": name, "args": args, "result": None,
                  "event": threading.Event()}
        self._phone_action_signal.emit(holder)
        if not holder["event"].wait(25):
            return {"ok": False,
                    "message": "The PC window did not answer in time. "
                               "Nothing was changed from the phone."}
        return holder["result"]

    def _run_phone_action(self, holder):
        try:
            holder["result"] = self._do_phone_control(
                holder["name"], *holder["args"])
        except Exception as exc:
            holder["result"] = {
                "ok": False,
                "message": "That did not work on the PC: %s"
                           % _clean(exc, 160)}
        finally:
            holder["event"].set()

    def _do_phone_control(self, name, *args):
        if name == "refresh":
            self._refresh_now()
            return {"ok": True,
                    "message": "PC screen refreshed from saved state. "
                               "No market request was made; the lanes "
                               "keep their own paced checks."}
        if name == "ask":
            text = str(args[0] if args else "").strip()
            if classify_request(text) != "read_only":
                return {"ok": False,
                        "message": "Questions only on the phone, so "
                                   "nothing started. Emergency Stop "
                                   "and Resume live on the phone "
                                   "Settings screen; jobs and choices "
                                   "stay on the PC."}
            if not self.state:
                return {"ok": False,
                        "message": "The PC has no screen pushed yet."}
            # The state already on screen, the same answer the PC
            # chat gives a question. Never trades, never starts work.
            return {"ok": True,
                    "message": _clean(self._answer_question(text), 900)}
        if name in ("stop", "resume"):
            self.refresh_all()      # decide from the truth, not a stale screen
            if name == "stop":
                if self.state.get("stopped"):
                    return {"ok": True,
                            "message": "Emergency Stop was already on. "
                                       "No new trades or work; open "
                                       "trades stay watched."}
                if not self._stop_everything(show=False):
                    return {"ok": False,
                            "message": "That did not stop. Nothing "
                                       "was changed."}
                return {"ok": True,
                        "message": "Emergency Stop is on. No new trades "
                                   "or work. Trades already open stay "
                                   "watched and sell by their own plan."}
            if not self.state.get("stopped"):
                return {"ok": True,
                        "message": "Emergency Stop was already off."}
            if not self._resume_all(ask=False):
                return {"ok": False,
                        "message": "That did not resume. The stop is "
                                   "still on."}
            return {"ok": True,
                    "message": "Resumed. New trades and new work may "
                               "start again; cancelled entries stay "
                               "cancelled."}
        return {"ok": False, "message": "Nothing is here."}

    def _refresh_phone_line(self):
        self._sync_real_banner()
        status = self.phone_deck.status()
        self.phone_btn.setText("Phone on" if status["running"]
                               else "Phone")
        label = getattr(self, "_phone_connected", None)
        if label is None:
            return
        if not status["running"]:
            label.setText("Phone is off. The old link is dead.")
            return
        if status["last_seen"]:
            age = time.time() - status["last_seen"]
            text = ("%s — last seen %s ago. It updates every 3 "
                    "seconds while the page is open."
                    % ("Phone connected" if age < 12
                       else "Phone was connected", age_text(age)))
        else:
            text = "No phone has connected yet this session."
        if status["auth_failures"]:
            text += " %s wrong-link %s turned away." % (
                status["auth_failures"],
                "try" if status["auth_failures"] == 1 else "tries")
        label.setText(text)

    def _phone_dialog(self):
        """Turn the deck on if needed, then the code plus plain link.

        The pop-up opens either way: a QR that cannot draw never
        becomes silence, and the link is always there to type."""
        box = self._phone_dialog_box
        if box is not None and box.isVisible() \
                and self.phone_deck.running:
            box.raise_()
            box.activateWindow()
            return True
        if not self.phone_deck.running:
            try:
                self.phone_deck.start()
            except DeckError as exc:
                self._say("Phone", str(exc))
                return False
            self.phone_deck.set_snapshot(self.state)
            # Host and port only -- the session link itself is never
            # written to a log.
            self.log.info("phone deck on %s:%d",
                          self.phone_deck.host, self.phone_deck.port)
        status = self.phone_deck.status()
        dialog = QDialog(self)
        dialog.setWindowTitle("DUBHUB on your phone")
        lay = QVBoxLayout(dialog)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(9)
        lay.addWidget(_text("DUBHUB on your phone", "title"))
        lay.addWidget(_text(
            "Same Wi-Fi as this PC. Scan the code, or type the link. "
            "The phone shows this exact screen — fake money only — "
            "and can refresh, answer questions, and Emergency Stop "
            "or Resume from its Settings screen.", "guide"))
        if not status["lan"]:
            lay.addWidget(_text(
                "This PC does not look like it is on a home network "
                "right now, so the phone probably cannot reach this "
                "link. Join the Wi-Fi, turn Phone off and on again.",
                "guide"))
        code = QLabel()
        code.setAlignment(Qt.AlignCenter)
        pixmap = qr_pixmap(self.phone_deck.url, scale=6)
        if pixmap is not None and not pixmap.isNull():
            code.setPixmap(pixmap)
            code.setFixedSize(pixmap.size())
            code.setScaledContents(False)
        else:
            code.setText("The code could not be drawn — type the "
                         "link below instead.")
            code.setWordWrap(True)
        lay.addWidget(code, 0, Qt.AlignCenter)
        link = _text(self.phone_deck.url, "plainText")
        link.setTextInteractionFlags(Qt.TextSelectableByMouse)
        link.setAlignment(Qt.AlignCenter)
        lay.addWidget(link)
        self._phone_connected = _text("", "guide")
        lay.addWidget(self._phone_connected)
        lay.addWidget(_text(
            "One link for this session, home network only. Turning "
            "Phone off kills it; the next link is a new one. Closing "
            "this box leaves Phone on.", "hint"))
        row = QHBoxLayout()
        off = QPushButton("Turn Phone off")

        def _off():
            self.phone_deck.stop()
            self._refresh_phone_line()
            dialog.close()
        off.clicked.connect(_off)
        close = QPushButton("Close")
        close.clicked.connect(dialog.close)
        row.addWidget(off)
        row.addStretch()
        row.addWidget(close)
        lay.addLayout(row)
        self._phone_dialog_box = dialog
        self._refresh_phone_line()
        dialog.resize(460, 780)
        dialog.show()
        return True

    def closeEvent(self, event):
        for timer in (self.trade_timer, self.open_timer, self.swarm_timer,
                      self.swarm_first_timer, self.refresh_timer,
                      self.phone_timer):
            timer.stop()
        self.phone_deck.stop()   # the session link dies with the window
        for thread in (self.trade_thread, self.job_thread,
                       self.swarm_thread, self._state_thread,
                       getattr(self, "_backup_thread", None)):
            if thread is not None and thread.isRunning():
                thread.wait(5000)
        QSettings("BrokeNBored", "AgentFarm").setValue(
            "geometry", self.saveGeometry())
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setStyleSheet(STYLE)
    farm = Farm(data_dir())
    # Joshua's rule (2026-12-24): a fresh build starts a fresh
    # book. The watcher's start checks the same thing; whichever
    # runs first does it, once, and the other's check matches
    # the fresh book's stamp and leaves it alone.
    farm.ensure_book_matches_version()
    window = Window(farm)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
