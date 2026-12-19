"""Event triggers (Joshua, 2026-12-19): workers run when their
work arrives, not when a timer notices.

A settlement or grading landing fires an evidence alert at
that moment, and the history crew's analysts run on the event
in the next records pass with their throttles bypassed -- the
throttles survive only as named backstops for evidence that
arrived without an event. A lane error alerts on the
transition, a pause expiry alerts when the lane's own
scheduling wakes, a database-size crossing runs the keeper's
maintenance pass on the event, and an in-process alert wakes
the watcher's records thread at once.
"""
import json
import threading
import time
import unittest

from tests.test_all_data_learning_visible import cand, make
from agent_farm import architecture as arch
from agent_farm import events
from agent_farm.picks import MAIN_RULE


def alerts(farm, process=None, kind=None):
    arch.ensure_schema(farm)
    out = []
    for r in farm.q("SELECT * FROM process_events ORDER BY id"):
        if r["decision"] != "alert":
            continue
        if process and r["process"] != process:
            continue
        try:
            body = json.loads(r["payload"] or "{}")
        except Exception:
            body = {}
        if kind and body.get("kind") != kind:
            continue
        out.append((r, body))
    return out


class SettlementEvent(unittest.TestCase):
    def test_settlement_fires_evidence_alert_at_the_finish(self):
        tmp, farm, p, now = make(False)
        try:
            rows = p.evaluate([cand()], now)
            self.assertEqual(len(rows), 1)
            row = farm.q("SELECT * FROM dynamic_picks "
                         "ORDER BY id DESC LIMIT 1")[0]
            row["pnl"] = 5.0
            p._finish(row, now + 30, "Window ended: resolved.")
            found = alerts(farm, process="evidence",
                           kind="settlement")
            self.assertEqual(len(found), 1)
            r, body = found[0]
            self.assertEqual(r["ts"], now + 30)
            self.assertEqual(body["pick_id"], row["id"])
            self.assertEqual(r["platform"], "kalshi")
            self.assertEqual(events.pending_evidence_ts(farm),
                             now + 30)
        finally:
            tmp.cleanup()


class HistoryRunsOnTheEvent(unittest.TestCase):
    def test_history_pass_runs_on_the_event_not_the_throttle(self):
        tmp, farm, p, now = make(True)
        try:
            out1 = arch.history_cycle(farm, now)
            self.assertTrue(out1["ran"])
            # Inside every throttle window, the clock alone runs
            # nothing.
            self.assertIn("skipped", arch.history_cycle(farm,
                                                        now + 30))
            # A settlement lands: the event, not the clock.
            events.emit_evidence(farm, events.SETTLEMENT,
                                 "a pick settled", platform="kalshi",
                                 now=now + 60)
            out2 = arch.history_cycle(farm, now + 90)
            self.assertTrue(out2["ran"])
            self.assertEqual(out2["trigger"], "evidence_event")
            # The analysts themselves ran, forced past their own
            # throttles: their review stamps moved to this pass.
            for key in ("allocation_last_review",
                        "edge_last_review", "governor_last_review"):
                self.assertEqual(float(farm.get_setting(key)),
                                 now + 90, key)
            # The event is consumed; with nothing new, the pass
            # is quiet again inside the window.
            self.assertIn("skipped", arch.history_cycle(farm,
                                                        now + 120))
        finally:
            tmp.cleanup()

    def test_backstop_timer_catches_evidence_without_an_event(self):
        tmp, farm, p, now = make(False)
        try:
            self.assertTrue(arch.history_cycle(farm, now)["ran"])
            # A settled row appears the old way -- written
            # directly, no event fired. Deliberately missed.
            farm.ex("INSERT INTO dynamic_picks(created,lane,"
                    "symbol,rule,side,state,price,dollars,pnl,"
                    "numbers,outcome_ts) VALUES(?,'kalshi',"
                    "'OLD1',?,'yes','settled',0.10,10,-3,?,?)",
                    (now, MAIN_RULE,
                     json.dumps({"timeframe": "15m"}), now))
            self.assertIsNone(events.pending_evidence_ts(farm))
            self.assertIn("skipped", arch.history_cycle(farm,
                                                        now + 60))
            # Past the backstop cadence, the timer catches it:
            # the pass runs and the analysts review the record.
            out = arch.history_cycle(farm, now + 601)
            self.assertTrue(out["ran"])
            self.assertEqual(out["trigger"], "backstop_timer")
            self.assertEqual(
                float(farm.get_setting("allocation_last_review")),
                now + 601)
        finally:
            tmp.cleanup()


class AnalystForce(unittest.TestCase):
    def test_reviews_run_forced_inside_their_throttle(self):
        from agent_farm import allocation, edge, governor
        tmp, farm, p, now = make(True)
        try:
            for key in ("allocation_last_review",
                        "edge_last_review", "governor_last_review"):
                farm.set_setting(key, repr(now))
            # On the clock alone, all three stand down.
            self.assertIn("skipped",
                          allocation.review_all(farm, now + 10))
            self.assertEqual(edge.review_all(farm, now + 10), {})
            self.assertIn("skipped",
                          governor.review_all(farm, now + 10))
            # On the event, all three run in the same pass.
            self.assertTrue(allocation.review_all(
                farm, now + 10, force=True)["ran"])
            self.assertNotEqual(
                edge.review_all(farm, now + 10, force=True), {})
            self.assertTrue(governor.review_all(
                farm, now + 10, force=True)["ran"])
        finally:
            tmp.cleanup()


class LaneAlerts(unittest.TestCase):
    def test_lane_error_alert_fires_on_the_transition(self):
        tmp, farm, p, now = make(False)
        try:
            t = farm.trading
            t.heartbeat("kalshi-15m", "ok", "checked", {},
                        now=now, ok=True)
            t.heartbeat("kalshi-15m", "error", "feed exploded",
                        {}, now=now + 60, ok=False)
            found = alerts(farm, process="lane.error",
                           kind="lane_error")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][0]["ts"], now + 60)
            # The same failure beating again is not a new alert;
            # the first one already names it.
            t.heartbeat("kalshi-15m", "error", "feed exploded",
                        {}, now=now + 120, ok=False)
            self.assertEqual(
                len(alerts(farm, process="lane.error",
                           kind="lane_error")), 1)
            # Recovery, then a new failure: a new alert.
            t.heartbeat("kalshi-15m", "ok", "checked", {},
                        now=now + 180, ok=True)
            t.heartbeat("kalshi-15m", "error", "feed exploded",
                        {}, now=now + 240, ok=False)
            self.assertEqual(
                len(alerts(farm, process="lane.error",
                           kind="lane_error")), 2)
        finally:
            tmp.cleanup()

    def test_pause_expiry_alert_fires_when_the_lane_wakes(self):
        tmp, farm, p, now = make(False)
        try:
            t = farm.trading
            t.heartbeat("kalshi-15m", "paused",
                        "429 pause: resumes later", {},
                        now=now, ok=False)
            # A pause is correct behaviour, never an error alert.
            self.assertEqual(alerts(farm, process="lane.error",
                                    kind="lane_error"), [])
            self.assertEqual(alerts(farm, process="lane.pause",
                                    kind="pause_expired"), [])
            # The lane's own scheduling wakes at expiry; its
            # first good check is the wake landing, and the
            # alert fires at that moment.
            t.heartbeat("kalshi-15m", "ok", "checked", {},
                        now=now + 300, ok=True)
            found = alerts(farm, process="lane.pause",
                           kind="pause_expired")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][0]["ts"], now + 300)
        finally:
            tmp.cleanup()


class DatabaseThreshold(unittest.TestCase):
    def test_threshold_event_and_forced_pass(self):
        from agent_farm import records
        tmp, farm, p, now = make(False)
        try:
            keeper = records.RecordsKeeper(farm)
            # Under the real measured lines, a fresh small
            # database crosses nothing.
            self.assertIsNone(keeper._db_threshold_event(now))
            old = (records.DB_FREELIST_MIN_BYTES,
                   records.DB_FREELIST_MIN_FRACTION,
                   records.DB_GROWTH_STEP_BYTES)
            records.DB_FREELIST_MIN_BYTES = 0
            records.DB_FREELIST_MIN_FRACTION = 0.0
            records.DB_GROWTH_STEP_BYTES = 0
            try:
                ev = keeper._db_threshold_event(now)
                self.assertIsNotNone(ev)
                first = keeper.run_due(now)
                self.assertTrue(first["ran"])
                # The daily boundary alone puts the next pass
                # off for a day...
                self.assertFalse(keeper.run_due(now + 60)["ran"])
                # ...but the threshold event runs it now.
                forced = keeper.run_due(now + 60, force_event=ev)
                self.assertTrue(forced["ran"])
                self.assertEqual(forced["trigger"],
                                 "db_threshold_event")
            finally:
                (records.DB_FREELIST_MIN_BYTES,
                 records.DB_FREELIST_MIN_FRACTION,
                 records.DB_GROWTH_STEP_BYTES) = old
        finally:
            tmp.cleanup()


class RecordsWake(unittest.TestCase):
    def test_records_thread_wakes_on_an_in_process_alert(self):
        from agent_farm import watcher
        tmp, farm, p, now = make(False)
        try:
            watcher._RECORDS_WAKE.clear()
            events.subscribe(watcher._on_program_event)
            stop = threading.Event()
            started = time.monotonic()
            events.emit_evidence(farm, events.SETTLEMENT,
                                 "a pick settled",
                                 platform="kalshi", now=now)
            # The alert itself set the wake, in the emitting
            # moment -- no cadence boundary was crossed.
            self.assertTrue(watcher._RECORDS_WAKE.is_set())
            self.assertFalse(watcher._records_wait(stop, 30))
            self.assertLess(time.monotonic() - started, 10)
        finally:
            tmp.cleanup()
            watcher._RECORDS_WAKE.clear()


if __name__ == "__main__":
    unittest.main()
