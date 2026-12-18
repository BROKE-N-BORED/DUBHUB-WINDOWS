"""Test-only proof seeding.

Production defaults to nothing qualified. Tests that exercise the
machinery downstream of the proof gate seed an explicit registry +
proof record here, in their own throwaway database only -- never a
claim that any real strategy is proven.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.control import (coin_variant_id, ensure_schema,
                                kalshi_variant_id)

FEE = "test-fee-v1"
SNAP = "test-snapshot"
KALSHI_TFS = ("5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h",
              "1d", "7d", "1w", "unknown")
COIN_TFS = ("1m", "5m", "15m", "1h", "1d")
COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK",
         "LTC", "BCH")


def qualify(farm, variant_id, lane, timeframe="15m"):
    ensure_schema(farm)
    farm.set_setting("proof_min_oos_trades_%s" % lane, "50")
    farm.set_setting("proof_min_dollars_per_day_%s" % lane, "1")
    with farm.lock:
        farm.db.execute(
            "INSERT OR IGNORE INTO strategy_registry VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?)",
            (variant_id, lane, "test-hash", '{"fixture": 1}', "test", timeframe,
             "minute", FEE, SNAP, 0.0, "shadow"))
        farm.db.execute(
            "INSERT INTO strategy_proof_records(variant_id,"
            "recorded_ts,oos_trades,expectancy_after_costs,"
            "expectancy_lower_bound,expected_dollars_per_day,"
            "max_drawdown_dollars,worst_loss_dollars,beats_cash,"
            "beats_market_baseline,data_snapshot_id,"
            "fee_schedule_version,notes) VALUES(?,?,?,?,?,?,?,?,?,"
            "?,?,?,?)",
            (variant_id, 1.0, 200, 0.05, 0.01, 5.0, 20.0, 10.0, 1, 1,
             SNAP, FEE, "test fixture only"))
        farm.db.commit()


def qualify_test_strategies(farm):
    ensure_schema(farm)
    rows = [(kalshi_variant_id("BTC", tf), "kalshi", tf)
            for tf in KALSHI_TFS]
    rows += [(coin_variant_id(c + "-USD", s, tf), "coins", tf)
             for c in COINS
             for s in ("CYCLE_GRID", "TREND_PULLBACK")
             for tf in COIN_TFS]
    for lane in ("kalshi", "coins", "arbitrage", "price_gap"):
        farm.set_setting("proof_min_oos_trades_%s" % lane, "50")
        farm.set_setting("proof_min_dollars_per_day_%s" % lane, "1")
    with farm.lock:
        farm.db.executemany(
            "INSERT OR IGNORE INTO strategy_registry VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?)",
            [(v, lane, "test-hash", '{"fixture": 1}', "test", tf, "minute", FEE,
              SNAP, 0.0, "shadow") for v, lane, tf in rows])
        farm.db.executemany(
            "INSERT INTO strategy_proof_records(variant_id,"
            "recorded_ts,oos_trades,expectancy_after_costs,"
            "expectancy_lower_bound,expected_dollars_per_day,"
            "max_drawdown_dollars,worst_loss_dollars,beats_cash,"
            "beats_market_baseline,data_snapshot_id,"
            "fee_schedule_version,notes) VALUES(?,?,?,?,?,?,?,?,?,"
            "?,?,?,?)",
            [(v, 1.0, 200, 0.05, 0.01, 5.0, 20.0, 10.0, 1, 1, SNAP,
              FEE, "test fixture only") for v, _l, _t in rows])
        farm.db.commit()
    return farm
