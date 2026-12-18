"""Changing plans and strategy -- only controls the backend honors.

Kalshi/Polymarket edits go through picks.update_pick_plan; coin
edits through spot.update_campaign_plan. This module never writes
plan JSON itself. Test-book and price-gap trades have no honest
per-trade slider. Future numbers are visible together: loss,
profit, set-aside, three shown caps, and new paper-test sizes.
Cap defaults were not silently shrunk. Paper only.
"""
import json, time
from . import ev as ev_mod
from .money import pick_close_ts, vault_status

def _row(farm, trade_id):
    rows=farm.q("SELECT * FROM dynamic_picks WHERE id=?",(trade_id,))
    return rows[0] if rows else None

def _json(text):
    try:
        out=json.loads(text or "{}")
        return out if isinstance(out,dict) else {}
    except Exception: return {}

def plan_control(farm, trade_id, now=None):
    row=_row(farm,trade_id)
    if not row: return {"kind":"none","why":"This trade is not on record."}
    if row["state"] not in ("open","pending"):
        return {"kind":"none","why":"This trade already finished; its record stays as it happened."}
    if row["lane"] in ("kalshi","shadow-kalshi","polymarket"):
        close=pick_close_ts(farm.db,row)
        if close is not None and (time.time() if now is None else now) >= close:
            return {"kind":"none","closed_waiting":True,"close_ts":close,
                    "why":"This market is already closed, waiting for its result. "
                          "There is nobody to sell to and its plan cannot change "
                          "anything now, so the plan sliders and Stop this trade "
                          "are off. It finishes by itself when the result lands."}
    plan=_json(row.get("plan"))
    if row["lane"]=="kalshi":
        if not plan.get("dollars"):
            return {"kind":"none","why":"No plan was saved with this trade, so there is nothing safe to change."}
        return {"kind":"kalshi","plan":plan,"stop_pct":float(plan.get("stop_loss_pct") or 20),
                "profit_pct":float(plan.get("profit_pct") or 30),
                "exit_seconds_left":plan.get("exit_seconds_left"),
                "hold_to_settlement":bool(plan.get("hold_to_settlement"))}
    if row["lane"]=="polymarket":
        return {"kind":"polymarket","plan":plan,"early_sell_bid":float(plan.get("early_sell_bid") or .97)}
    if row["lane"]=="coins" and row.get("external_id"):
        rows=farm.q("SELECT * FROM spot_campaigns WHERE id=?",(row["external_id"],))
        if rows and str(rows[0].get("state") or "").upper()!="CLOSED":
            cfg=(_json(rows[0].get("params")).get("cfg") or {})
            if cfg.get("goal_pct") is not None:
                return {"kind":"coins","campaign_id":rows[0]["id"],"goal_pct":float(cfg["goal_pct"]),
                        "drawdown_pct":float(cfg.get("drawdown_pct") or 6),"days":cfg.get("days")}
        return {"kind":"none","why":"This coin trade's plan was not saved, so nothing safe to change."}
    return {"kind":"none","why":"This trade finishes under its saved rules. There is no safe slider for it."}

def apply_trade_plan(farm,trade_id,stop_pct=None,profit_pct=None,exit_seconds_left="keep",
                     goal_pct=None,drawdown_pct=None,early_sell_bid=None,
                     hold_to_settlement=None,days=None):
    c=plan_control(farm,trade_id)
    if c["kind"]=="kalshi":
        dollars=float(c["plan"]["dollars"]); changes={}
        if stop_pct is not None:
            stop_pct=float(stop_pct); changes.update(stop_loss_pct=stop_pct,stop_loss_dollars=round(dollars*stop_pct/100,4))
        if profit_pct is not None:
            profit_pct=float(profit_pct); changes.update(profit_pct=profit_pct,profit_dollars=round(dollars*profit_pct/100,4))
        if exit_seconds_left!="keep": changes["exit_seconds_left"]=exit_seconds_left
        if hold_to_settlement is not None: changes["hold_to_settlement"]=bool(hold_to_settlement)
        return farm.trading.picks.update_pick_plan(trade_id,changes)
    if c["kind"]=="polymarket":
        return farm.trading.picks.update_pick_plan(trade_id,{"early_sell_bid":early_sell_bid} if early_sell_bid is not None else {})
    if c["kind"]=="coins":
        return farm.spot.update_campaign_plan(c["campaign_id"],goal_pct=goal_pct,drawdown_pct=drawdown_pct,days=days)
    return {"ok":False,"text":c.get("why") or "Nothing changed."}

def current_strategy(farm):
    picks=farm.trading.picks; s=picks.settings(); limits=picks.effective_limits()
    return {"vault_pct":s.get("vault_pct"),"vault":vault_status(farm),
      "allowance":s.get("allowance"),"account_worth":limits.get("account_worth"),
      "per_trade":True,"global_strategy_settings":None,
      "text":"No set of settings affects almost all trades. Each pick gets its own size, bar and exit from its crew, real market and book, exact fees, time, learning records, actual cash and competing picks.",
      "kalshi_on":farm.get_setting("trading_recording")=="1",
      "gaps_on":farm.get_setting("price_gaps_off")!="1",
      "polymarket_on":farm.get_setting("polymarket_off")!="1",
      "coins_on":farm.get_setting("spot_continuous")=="1"}

def apply_strategy(farm,trade_loss_pct=None,profit_pct=None,vault_pct=None,per_trade_pct=None,
                   exposure_pct=None,correlation_pct=None,test_pct_unproven=None,
                   test_pct_positive=None,depth_share=None,polymarket_on=None,coins_on=None,kalshi_on=None,gaps_on=None):
    # Legacy global strategy arguments are accepted only so old
    # callers do not crash; they are deliberately never saved/read.
    values={}
    if vault_pct is not None: values["vault_pct"]="%g"%max(0,min(100,float(vault_pct)))
    if values: farm.trading.picks.save_settings(values)
    if polymarket_on is not None: farm.set_setting("polymarket_off","0" if polymarket_on else "1")
    if coins_on is not None: farm.set_setting("spot_continuous","1" if coins_on else "0")
    if kalshi_on is not None: farm.set_setting("trading_recording","1" if kalshi_on else "0")
    if gaps_on is not None: farm.set_setting("price_gaps_off","0" if gaps_on else "1")
    return {"ok":True,"strategy":current_strategy(farm),
      "text":"Saved for future trades only. Open trades keep their own plans and past records stay as they happened."}
