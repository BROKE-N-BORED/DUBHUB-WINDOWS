"""Judging isolation: a picks judging failure inside one poll is
recorded on that poll's own result and the cycle keeps everything it
already did (v2.4.16).

Before the fix, the picks call in __poll_once (on_poll, or
process_kalshi for a held pick) was the one step of the cycle with no
isolation: when the poll's front half ran past the judging deadline
on a slow disk, the chain's first-slice TimeoutError escaped the
poll, and recording_poll replaced the whole result with an empty
one -- priority, the broad lanes (kalshi-longer / kalshi-5m) and the
shadow path all lost that cycle. These tests stub the judging call
itself to raise exactly that TimeoutError and pin the new contract:
the poll completes, the error lands in result.errors, the broad
lanes still run, and the shadow step still receives the real
result."""
import sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).parent.parent)); sys.path.insert(0, str(Path(__file__).parent))
from test_trading import TradingCase

# The exact raise picks._check_deadline makes when the budget is
# already gone before the first slice: the batch is put back, no
# money moved, and the caller's handling decides what rests.
JUDGE_TIMEOUT = TimeoutError(
    "Judging ran out of its time budget, so the whole batch was put "
    "back: no pick, no half-judged trade and no money moved. The "
    "next check judges current prices instead.")


class TestJudgingIsolation(TradingCase):
    def _broad_lane_spies(self):
        calls = {"fast": 0, "scout": 0}
        fast0 = self.t.scout_fast_kalshi
        scout0 = self.t.scout_kalshi

        def fast(now, snap, cycle=None):
            calls["fast"] += 1
            return fast0(now, snap, cycle=cycle)

        def scout(now, snap, cycle=None):
            calls["scout"] += 1
            return scout0(now, snap, cycle=cycle)

        self.t.scout_fast_kalshi = fast
        self.t.scout_kalshi = scout
        return calls

    def _judging_errors(self, result):
        return [e for e in result.errors if e.startswith("Pick judging:")]

    def test_on_poll_timeout_recorded_and_cycle_completes(self):
        calls = self._broad_lane_spies()
        with mock.patch.object(self.t.picks, "enabled",
                               return_value=True), \
                mock.patch.object(self.t.picks, "on_poll",
                                  side_effect=JUDGE_TIMEOUT):
            r = self.t.poll_once(now=self.now)
        # The front half's work survives: this is the real poll
        # result, not the empty replacement recording_poll used to
        # substitute when the exception escaped.
        self.assertIsNotNone(r.snapshot)
        self.assertIsNotNone(r.market)
        errs = self._judging_errors(r)
        self.assertEqual(len(errs), 1, r.errors)
        self.assertIn("TimeoutError", errs[0])
        self.assertIn("Judging ran out of its time budget", errs[0])
        # The broad lanes still ran on this cycle's result.
        self.assertEqual(calls, {"fast": 1, "scout": 1})
        self.assertIsNotNone(r.fast)
        self.assertIsNotNone(r.scout)

    def test_process_kalshi_timeout_recorded_and_cycle_completes(self):
        # The held-pick branch (dynamic picks off, a main pick
        # already in) is inside the same isolation.
        calls = self._broad_lane_spies()
        with mock.patch.object(self.t.picks, "enabled",
                               return_value=False), \
                mock.patch.object(self.t.picks, "process_kalshi",
                                  side_effect=JUDGE_TIMEOUT), \
                mock.patch.object(
                    self.t, "_busy_kalshi",
                    return_value={"KXBTC15M-LIVE": {
                        "ticker": "KXBTC15M-LIVE", "state": "open",
                        "kinds": {"pick"}}}):
            r = self.t.poll_once(now=self.now)
        self.assertIsNotNone(r.snapshot)
        errs = self._judging_errors(r)
        self.assertEqual(len(errs), 1, r.errors)
        self.assertIn("Judging ran out of its time budget", errs[0])
        self.assertEqual(calls, {"fast": 1, "scout": 1})

    def test_any_judging_exception_is_isolated_not_just_timeouts(self):
        with mock.patch.object(self.t.picks, "enabled",
                               return_value=True), \
                mock.patch.object(self.t.picks, "on_poll",
                                  side_effect=RuntimeError("boom")):
            r = self.t.poll_once(now=self.now)
        self.assertIsNotNone(r.snapshot)
        self.assertEqual(self._judging_errors(r),
                         ["Pick judging: RuntimeError: boom"])

    def test_recording_poll_shadow_gets_the_real_result(self):
        self.farm.set_setting("trading_recording", "1")
        seen = {}

        def shadow_spy(farm, now, result, allow_fetch=True):
            seen["result"] = result
            return {"ran": True}

        with mock.patch.object(self.t.picks, "enabled",
                               return_value=True), \
                mock.patch.object(self.t.picks, "on_poll",
                                  side_effect=JUDGE_TIMEOUT), \
                mock.patch("agent_farm.shadow.shadow_cycle",
                           side_effect=shadow_spy):
            r = self.t.recording_poll(now=self.now)
        # The shadow step received this cycle's real result -- the
        # saved snapshot and the recorded judging error -- not an
        # empty PollResult standing in for a discarded cycle.
        self.assertIs(seen["result"], r)
        self.assertIsNotNone(r.snapshot)
        self.assertEqual(len(self._judging_errors(r)), 1, r.errors)
        self.assertFalse(any("Kalshi check stopped" in e
                             for e in r.errors), r.errors)
        self.assertEqual(r.shadow, {"ran": True})


if __name__ == "__main__":
    unittest.main()
