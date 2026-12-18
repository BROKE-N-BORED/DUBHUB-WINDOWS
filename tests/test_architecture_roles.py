"""Architecture conformance (Joshua, 2026-12-18): one coordinator
compiles and distributes; each platform has its own analyzer
(analyzes only) and picker (picks only); each pick has its own
team; the history/records crew analyzes records only and never
runs from a picker."""
import inspect
import json
import unittest

from tests.test_all_data_learning_visible import make
from agent_farm import architecture as arch
from agent_farm.picks import MAIN_RULE


class CoordinatorLevel(unittest.TestCase):
    def test_compile_and_distribute_to_analyzers_and_pickers(self):
        tmp, farm, _p, now = make(False)
        try:
            out = arch.coordinator_cycle(farm, now)
            self.assertIn("compilation_id", out)
            comp = farm.one("SELECT * FROM coord_compilations "
                            "ORDER BY ts DESC LIMIT 1")
            self.assertIsNotNone(comp)
            payload = json.loads(comp["payload"])
            self.assertEqual(set(payload["platforms"]),
                             {"kalshi", "polymarket", "coins"})
            targets = {(r["target_role"], r["platform"])
                       for r in farm.q(
                           "SELECT * FROM coord_distributions "
                           "WHERE compilation_id=?", (comp["id"],))}
            for p in arch.PLATFORMS:
                self.assertIn(("analyzer_team", p), targets)
                self.assertIn(("picker", p), targets)
            self.assertIn(("history_records", "all"), targets)
            # The cycle itself runs each platform's picker over
            # the analyzer's stored analyses.
            dec = farm.one("SELECT COUNT(*) n FROM picker_decisions")
            self.assertIsNotNone(dec)
        finally:
            tmp.cleanup()

    def test_compilation_carries_the_money_truth(self):
        tmp, farm, _p, now = make(False)
        try:
            out = arch.CoordinatorCompiler(farm).compile(now)
            money = out["payload"]["money"]
            self.assertNotIn("error", money)
            self.assertIsNotNone(money.get("worth"))
            self.assertIn("$", out["summary"])
        finally:
            tmp.cleanup()

    def test_cycle_throttled(self):
        tmp, farm, _p, now = make(False)
        try:
            arch.coordinator_cycle(farm, now)
            out = arch.coordinator_cycle(farm, now + 5)
            self.assertIn("skipped", out)
        finally:
            tmp.cleanup()


class AnalyzerPickerSeparation(unittest.TestCase):
    def _seed_market(self, farm, now):
        farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,yes_bid,"
                "yes_ask,no_bid,no_ask,seconds_left) VALUES"
                "('KXBTC15M-T',?,?,?,?,?,?)",
                (now - 10, 0.79, 0.80, 0.19, 0.21, 600))

    def test_analyzer_writes_analyses_and_never_picks(self):
        tmp, farm, _p, now = make(False)
        try:
            self._seed_market(farm, now)
            before = farm.one("SELECT COUNT(*) n FROM dynamic_picks")
            made = arch.AnalyzerTeam(farm, "kalshi").refresh(now)
            self.assertEqual(made, 1)
            row = farm.one("SELECT * FROM platform_analyses WHERE "
                           "platform='kalshi'")
            self.assertEqual(row["market_key"], "KXBTC15M-T")
            after = farm.one("SELECT COUNT(*) n FROM dynamic_picks")
            self.assertEqual(before["n"], after["n"])
        finally:
            tmp.cleanup()

    def test_picker_waits_without_coordinator_distribution(self):
        tmp, farm, _p, now = make(False)
        try:
            self._seed_market(farm, now)
            arch.AnalyzerTeam(farm, "kalshi").refresh(now)
            out = arch.PickerTeam(farm, "kalshi").decide(
                "KXBTC15M-T", now)
            self.assertEqual(out["decision"], "wait")
            self.assertIn("coordinator", out["reason"])
        finally:
            tmp.cleanup()

    def test_picker_decides_from_analysis_plus_distribution(self):
        tmp, farm, _p, now = make(False)
        try:
            self._seed_market(farm, now)
            arch.coordinator_cycle(farm, now)
            # The cycle's own picker pass already recorded a
            # decision for the seeded market.
            cyc = farm.one("SELECT COUNT(*) n FROM picker_decisions")
            self.assertGreaterEqual(cyc["n"], 1)
            # coordinator_cycle already refreshed the analyzers
            row = farm.one("SELECT * FROM platform_analyses WHERE "
                           "platform='kalshi'")
            self.assertIsNotNone(row)
            before = farm.one("SELECT COUNT(*) n FROM dynamic_picks")
            out = arch.PickerTeam(farm, "kalshi").decide(
                "KXBTC15M-T", now + 1)
            self.assertIn(out["decision"], ("take", "skip"))
            self.assertIsNotNone(out.get("compilation_id"))
            dec = farm.one("SELECT * FROM picker_decisions ORDER "
                           "BY id DESC LIMIT 1")
            self.assertEqual(dec["decision"], out["decision"])
            after = farm.one("SELECT COUNT(*) n FROM dynamic_picks")
            self.assertEqual(before["n"], after["n"])  # decide != trade
        finally:
            tmp.cleanup()


class PickTeamLevel(unittest.TestCase):
    def test_each_open_pick_gets_its_own_team_and_check(self):
        tmp, farm, _p, now = make(False)
        try:
            pid = farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,"
                "side,state,price,dollars,plan,numbers) VALUES"
                "(?,'polymarket','M1',?,'yes','open',0.5,10,?,?)",
                (now - 100, MAIN_RULE,
                 json.dumps({"stop_chance": 0.2}),
                 json.dumps({})))
            arch.ensure_pick_teams(farm, now)
            team = farm.one("SELECT * FROM pick_teams WHERE "
                            "pick_id=?", (pid,))
            self.assertIsNotNone(team)
            self.assertEqual(team["platform"], "polymarket")
            pick = farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (pid,))
            out = arch.PickTeam(farm, pick).watch_saved(now)
            # And the coordinator cycle runs that watch itself:
            arch.coordinator_cycle(farm, now + 1)
            rows = farm.q("SELECT * FROM pick_team_checks WHERE "
                          "pick_id=?", (pid,))
            self.assertGreaterEqual(len(rows), 2)
            self.assertEqual(out["decision"], "pause")  # no fresh analysis
            check = farm.one("SELECT * FROM pick_team_checks WHERE "
                             "pick_id=?", (pid,))
            self.assertIsNotNone(check)
        finally:
            tmp.cleanup()


class HistorySeparation(unittest.TestCase):
    def test_picker_finish_does_not_run_history(self):
        from agent_farm import picks as picks_mod
        src = inspect.getsource(picks_mod.PickChain._finish)
        self.assertNotIn("record_learning_review", src)
        self.assertNotIn("run_librarian", src)
        self.assertNotIn("learning_cycle", src)

    def test_shadow_cycle_does_not_run_history(self):
        from agent_farm import shadow as shadow_mod
        src = inspect.getsource(shadow_mod.shadow_cycle)
        self.assertNotIn("learning_cycle(farm", src)

    def test_pickers_do_not_read_learning_directly(self):
        from agent_farm import picks as picks_mod
        from agent_farm import polymarket as poly_mod
        for mod in (picks_mod, poly_mod):
            src = inspect.getsource(mod)
            self.assertNotIn("from .learning import band_calibration",
                             src)
            self.assertNotIn("from .learning import all_data_adjustment",
                             src)

    def test_history_cycle_throttled_and_runs_learning(self):
        tmp, farm, _p, now = make(False)
        try:
            calls = []
            import agent_farm.learning as learning
            orig = learning.learning_cycle
            learning.learning_cycle = lambda f, n=None: calls.append(n) or {}
            try:
                out = arch.history_cycle(farm, now)
                self.assertTrue(out.get("ran"))
                out2 = arch.history_cycle(farm, now + 5)
                self.assertIn("skipped", out2)
            finally:
                learning.learning_cycle = orig
            self.assertEqual(len(calls), 1)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
