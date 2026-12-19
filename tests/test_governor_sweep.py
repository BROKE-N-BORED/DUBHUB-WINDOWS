"""Governor-principle sweep regressions (2026-12-19).

Joshua's order: no hard settings, no bandaids that spawn more
settings, no invented approval gates -- and afterward no silent
stops: every governing value traceable, every wait/skip/failure
written down with its reason at the point it happens.

These tests pin the sweep's fixes:
* starting fake money writes none of the dead dyn_* settings
  (the REPORT52 inert list, plus dyn_dynamic_bounds);
* a picker that must WAIT writes that wait into
  picker_decisions with the reason, instead of returning a
  dict nobody saves;
* a failed history/records step lands in process_events, not
  only in a return dict;
* a failed analyzer analytics call records why, instead of
  returning (None, None) silently;
* a planned sell reads no exit-permission record at all;
* the honesty bounds in picks.py and the coin freshness /
  dedupe windows in spot.py are derived from the lanes' own
  cadences, not standing numbers.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.test_all_data_learning_visible import make
from agent_farm import architecture as arch
from agent_farm import picks as picks_mod
from agent_farm import spot as spot_mod
from agent_farm import trading as trading_mod
from agent_farm.money import start_fake_money

DEAD_KEYS = ("dyn_per_trade_pct", "dyn_exposure_pct",
             "dyn_correlation_pct", "dyn_profit_pct",
             "dyn_trade_loss_pct", "dyn_test_pct_positive",
             "dyn_test_pct_unproven", "dyn_dynamic_bounds")


class DeadSettingsStayDead(unittest.TestCase):
    def test_start_writes_no_dead_dyn_keys(self):
        tmp, farm, _p, now = make(False)
        try:
            start_fake_money(farm, 100, start_watcher=False,
                             now=now)
            for key in DEAD_KEYS:
                self.assertEqual(farm.get_setting(key, ""), "",
                                 key)
        finally:
            tmp.cleanup()


class WaitsAndFailuresAreRecorded(unittest.TestCase):
    def test_picker_wait_without_distribution_is_recorded(self):
        tmp, farm, _p, now = make(False)
        try:
            out = arch.PickerTeam(farm, "kalshi").decide(
                "KXBTC15M-T", now)
            self.assertEqual(out["decision"], "wait")
            row = farm.one(
                "SELECT * FROM picker_decisions WHERE "
                "market_key='KXBTC15M-T' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(row)
            self.assertEqual(row["decision"], "wait")
            self.assertIn("no fresh compiled snapshot",
                          row["reason"])
        finally:
            tmp.cleanup()

    def test_picker_wait_without_analysis_is_recorded(self):
        tmp, farm, _p, now = make(False)
        try:
            arch.coordinator_cycle(farm, now)
            out = arch.PickerTeam(farm, "coins").decide(
                "NOPE-USD", now + 1)
            self.assertEqual(out["decision"], "wait")
            row = farm.one(
                "SELECT * FROM picker_decisions WHERE "
                "market_key='NOPE-USD' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(row)
            self.assertEqual(row["decision"], "wait")
            self.assertIn("no fresh analysis", row["reason"])
        finally:
            tmp.cleanup()

    def test_history_cycle_error_is_persisted(self):
        tmp, farm, _p, now = make(False)
        try:
            with mock.patch(
                    "agent_farm.allocation.review_all",
                    side_effect=RuntimeError("boom-allocation")):
                out = arch.history_cycle(farm, now)
            self.assertIn("allocation_error", out)
            row = farm.one(
                "SELECT * FROM process_events WHERE process="
                "'history_cycle.allocation_review' ORDER BY id "
                "DESC LIMIT 1")
            self.assertIsNotNone(row)
            self.assertIn("boom-allocation", row["reason"])
        finally:
            tmp.cleanup()

    def test_analyzer_analytics_failure_is_recorded(self):
        tmp, farm, _p, now = make(False)
        try:
            team = arch.AnalyzerTeam(farm, "kalshi")
            with mock.patch(
                    "agent_farm.analytics.current_features",
                    side_effect=RuntimeError("boom-features")):
                feats, pred = team.analytics(
                    {"standin": 100.0, "yes_ask": 0.5},
                    {"ticker": "KXBTC15M-T", "target": 100000},
                    {}, 600, now)
            self.assertIsNone(feats)
            self.assertIsNone(pred)
            row = farm.one(
                "SELECT * FROM process_events WHERE process="
                "'analyzer_team.analytics' ORDER BY id DESC "
                "LIMIT 1")
            self.assertIsNotNone(row)
            self.assertIn("boom-features", row["reason"])
            self.assertEqual(row["market_key"], "KXBTC15M-T")
        finally:
            tmp.cleanup()


class PlannedSellReadsNoPermission(unittest.TestCase):
    def test_exit_decision_never_reads_the_permission_table(self):
        tmp, farm, _p, now = make(False)
        try:
            hive = farm.trading
            hive.set_exit_permission("lane", "kalshi",
                                     "Ask me first")
            with mock.patch.object(
                    trading_mod.TradingHive, "exit_permission",
                    side_effect=AssertionError(
                        "the sell path read a permission")):
                out = hive.exit_decision(
                    "kalshi-pick:1", "kalshi", "kalshi-15m",
                    reason="planned profit", now=now)
            self.assertEqual(out["action"], "exit")
            self.assertIsNone(out["approval_id"])
            self.assertEqual(
                farm.q("SELECT * FROM approvals WHERE "
                       "kind='trade_exit'"), [])
        finally:
            tmp.cleanup()


class DeadSettingsSurfaceRemoved(unittest.TestCase):
    def test_fees_have_no_unreachable_typed_override_settings(self):
        # fees.preset_from_settings read <prefix>_fee_preset /
        # _maker_pct / _taker_pct settings that no screen, command
        # or caller anywhere could set or reach; the function had
        # zero callers. Venue fees come from the venues' own
        # dated presets, which stay.
        from agent_farm import fees
        self.assertFalse(hasattr(fees, "preset_from_settings"))


class CadenceDerivedBounds(unittest.TestCase):
    def test_picks_honesty_bounds_derive_from_poll_cadence(self):
        self.assertEqual(
            picks_mod.DATA_MAX_AGE,
            trading_mod.POLL_SECONDS + trading_mod.POLL_SECONDS // 2)
        self.assertEqual(picks_mod.DATA_MAX_APART,
                         trading_mod.POLL_SECONDS // 2)
        self.assertEqual(
            picks_mod.JUDGING_STALE_SECONDS,
            trading_mod.POLL_SECONDS + picks_mod.DATA_MAX_APART)

    def test_spot_freshness_derives_from_scan_cadence(self):
        self.assertEqual(spot_mod.FRESH_SECONDS,
                         2 * spot_mod.CONTINUOUS_SCAN_SECONDS)
        self.assertEqual(spot_mod.CANDIDATE_COOLDOWN_SECONDS,
                         12 * spot_mod.CONTINUOUS_SCAN_SECONDS)


if __name__ == "__main__":
    unittest.main()
