"""Packet learning from NEGATIVE evidence (packet_learning.py).

Joshua's order, 2026-12-19: the packets' negative record is
information -- learn from it and counter it.  And his correction
the same day, final: ONE direction only.  Positive packet
evidence keeps exactly the behavior it has always had; nothing
in the new mechanism may ease a bar, raise a chance, or enlarge
a size because evidence was positive.

Under test:
* a negative cell corrects a chance DOWN by its own measured
  bias (shrunk by the cell's own evidence weight), with the
  full record attached;
* a positive cell: the new mechanism moves NOTHING (the
  existing positive-fit path in packets.py is untouched and
  still behaves as its own tests assert);
* a counter derived from a negative cell proves itself on a
  held-out slice (demand the measured shortfall -> the cell's
  after-fee result recovers), is stored, recorded in the
  shared adjustments record, and steers through band
  calibration;
* a rigged counter -- a negative record that does not hold on
  the held-out slice -- ships NOTHING, while the cell's
  measured-bias correction still applies;
* a cell even the demand cannot save stands down, proven on
  the same held-out discipline.
"""
import json
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_all_data_learning_visible import make  # noqa: E402
from agent_farm import packets, packet_learning  # noqa: E402
from agent_farm.learning import band_calibration  # noqa: E402

FEE = 0.07


def _write_packet(tmp, fits, cells):
    path = os.path.join(tmp, "packets_v1.json")
    payload = {"version": packets.VERSION, "fits": fits,
               "base_rates": cells,
               "coin_reference": {"months": 59, "source": "test",
                                  "from_ts": 1, "to_ts": 2}}
    with open(path, "w") as fh:
        json.dump(payload, fh)
    return path


def _cell(rate, price_mean, n=1000, lo=0.10, hi=0.20):
    return {"lane": "kalshi", "band_lo": lo, "band_hi": hi,
            "category": "all", "horizon": "all",
            "vol_tier": "all", "n": n,
            "wins": int(round(rate * n)), "rate": rate,
            "price_mean": price_mean, "brier": 0.13,
            "source": "fixture-negative"}


def _history_table(farm):
    farm.ex("CREATE TABLE IF NOT EXISTS "
            "kalshi_history_calibration(ticker TEXT,"
            "predicted_up REAL, outcome_up INTEGER, ts REAL,"
            "outcome_ts REAL, bucket TEXT, yes_ask REAL,"
            "yes_bid REAL)")


def _history_rows(farm, rows, start_ts=1000000.0):
    """rows: list of (model, price, won) in time order."""
    _history_table(farm)
    for i, (model, price, won) in enumerate(rows):
        ts = start_ts + i * 60.0
        farm.ex("INSERT INTO kalshi_history_calibration"
                "(ticker,predicted_up,outcome_up,ts,outcome_ts,"
                "bucket,yes_ask,yes_bid) VALUES(?,?,?,?,?,?,?,?)",
                ("FIX%d" % i, model, won, ts, ts + 30.0, None,
                 price, price - 0.01))


class PacketLearningTests(unittest.TestCase):
    def setUp(self):
        self._old = packets._DATA_PATH

    def tearDown(self):
        packets._DATA_PATH = self._old

    def test_polymarket_band_rows_come_from_the_rowlevel_record(self):
        # v2.4.2 merge: Polymarket's row-level record (the
        # parquet built from the Becker archive) is band_rows'
        # source for the lane, and each row's model probability
        # is the packet band map's rate for the row's cell.
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except Exception:
            self.skipTest("pyarrow not available in this env")
        tmp, farm, _p, _now = make(False)
        try:
            cell = {"lane": "polymarket", "band_lo": 0.60,
                    "band_hi": 0.70, "category": "all",
                    "horizon": "all", "vol_tier": "all", "n": 900,
                    "wins": 558, "rate": 0.62, "price_mean": 0.65,
                    "brier": 0.21, "source": "fixture-rowlevel"}
            packets._DATA_PATH = _write_packet(tmp.name, [], [cell])
            packets.ensure_packets(farm)
            path = os.path.join(tmp.name, "polymarket_rowlevel.parquet")
            table = pa.table({
                "ts": [1000.0, 2000.0, 3000.0],
                "yes_price": [0.65, 0.61, 0.85],
                "yes_won": [1, 0, 1],
                "category": ["all", "all", "all"],
                "horizon": ["24h", "24h", "24h"],
                "vol_tier": ["high", "high", "high"]})
            pq.write_table(table, path)
            farm.set_setting("polymarket_rowlevel_path", path)
            rows = packet_learning.band_rows(farm, "polymarket",
                                             0.60, 0.70)
            # The 0.85 row is outside the band; the two inside
            # carry the packet cell's rate as their model.
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["won"] for r in rows], [1, 0])
            for r in rows:
                self.assertAlmostEqual(r["model"], 0.62)
            self.assertEqual([r["ts"] for r in rows],
                             [1000.0, 2000.0])
            # No record on disk -> no rows, never an invention.
            farm.set_setting("polymarket_rowlevel_path",
                             os.path.join(tmp.name, "missing.parquet"))
            self.assertEqual(packet_learning.band_rows(
                farm, "polymarket", 0.60, 0.70), [])
        finally:
            tmp.cleanup()

    # -- the signed correction --------------------------------

    def test_negative_cell_corrects_chance_down_by_measured_bias(self):
        tmp, farm, _p, now = make(False)
        try:
            # Prices in this cell averaged 15c; the chances
            # actually won 12% of the time: measured bias -0.03.
            packets._DATA_PATH = _write_packet(
                tmp.name, [], [_cell(0.12, 0.15, n=1000)])
            # Importing the packets is packets.py's job (its
            # existing paths do it); the worker reads what is
            # imported and never writes on a read path.
            packets.ensure_packets(farm)
            corr = packet_learning.negative_correction(
                farm, "kalshi", 0.16, price=0.15)
            self.assertIsNotNone(corr)
            weight = 1000.0 / 1025.0
            self.assertAlmostEqual(corr["prob"],
                                   0.16 - 0.03 * weight, places=6)
            self.assertLess(corr["prob"], 0.16)   # down, only
            self.assertEqual(corr["cell"]["n"], 1000)
            self.assertAlmostEqual(corr["cell"]["bias"], -0.03)
            self.assertEqual(corr["packet_version"],
                             packets.VERSION)
            # Through the pick's own entry point, with the
            # record riding on the band dict.
            band = band_calibration(farm, "kalshi", 0.16,
                                    price=0.15, side="yes",
                                    before=now)
            self.assertIn("packet_negative", band)
            self.assertAlmostEqual(band["prob"], corr["prob"],
                                   places=6)
        finally:
            tmp.cleanup()

    def test_positive_cell_new_mechanism_moves_nothing(self):
        tmp, farm, _p, now = make(False)
        try:
            # A POSITIVE cell (won 18% against 15c prices) and
            # a positive, steering fit: the new mechanism must
            # not move anything; the fit keeps exactly its
            # existing behavior (packets.packet_correction).
            fits = [{"lane": "kalshi", "method": "platt",
                     "params": {"a": 0.5, "b": 0.0},
                     "train_n": 6000, "test_n": 2700,
                     "brier_raw": 0.1331, "brier_market": 0.1321,
                     "brier_cal": 0.1200, "skill": 0.05,
                     "steers": True, "source": "fixture-positive",
                     "plain": "beat the market out-of-sample"}]
            packets._DATA_PATH = _write_packet(
                tmp.name, fits, [_cell(0.18, 0.15, n=1000)])
            packets.ensure_packets(farm)
            self.assertIsNone(packet_learning.negative_correction(
                farm, "kalshi", 0.16, price=0.15))
            self.assertIsNone(packet_learning.active_counter(
                farm, "kalshi", 0.15))
            band = band_calibration(farm, "kalshi", 0.16,
                                    price=0.15, side="yes",
                                    before=now)
            self.assertNotIn("packet_negative", band)
            self.assertNotIn("packet_counter", band)
            # The positive fit's own path is untouched: it
            # still steers exactly as packets.py computes it.
            direct = packets.packet_correction(
                farm, "kalshi", 0.16, market_price=0.15)
            self.assertIsNotNone(direct)
            self.assertAlmostEqual(band["prob"], direct["prob"],
                                   places=6)
        finally:
            tmp.cleanup()

    # -- the counter, proven held-out --------------------------

    def _rows_demand_proves(self):
        # 300 chances at 15c.  Fitting slice (first 210):
        # filler.  Held-out slice (last 90): 80 small-edge
        # chances that all lose, 10 big-edge chances that all
        # win -- the raw record loses, demanding the measured
        # shortfall (0.03) keeps only the winners.
        rows = [(0.16, 0.15, 1 if i % 3 else 0)
                for i in range(210)]
        rows += [(0.16, 0.15, 0)] * 80
        rows += [(0.25, 0.15, 1)] * 10
        return rows

    def test_counter_proves_on_held_out_slice(self):
        m = packet_learning.measure_cell(_cell(0.12, 0.15,
                                               n=2000))
        rows = [{"model": mo, "price": pr, "won": w,
                 "ts": 1000.0 + i * 60.0}
                for i, (mo, pr, w) in
                enumerate(self._rows_demand_proves())]
        train, test = packet_learning.split_rows(rows)
        verdict = packet_learning.prove_counter(m, train, test,
                                                FEE)
        self.assertEqual(verdict["status"], "proven")
        self.assertEqual(verdict["kind"], "extra_demand")
        self.assertAlmostEqual(verdict["extra_demand"], 0.03)
        self.assertAlmostEqual(verdict["size_factor"], 0.8)
        self.assertLess(verdict["test_raw"]["total"], 0)
        self.assertGreaterEqual(verdict["test_counter"]["total"],
                                0)

    def test_rigged_counter_fails_out_of_sample(self):
        tmp, farm, _p, now = make(False)
        try:
            # The packet cell says negative (12% vs 15c), but on
            # the held-out slice the raw chances WIN: the
            # negative record does not hold, so no counter may
            # ship -- while the cell's measured-bias correction
            # still applies, because the bias is a fact.
            packets._DATA_PATH = _write_packet(
                tmp.name, [], [_cell(0.12, 0.15, n=2000)])
            rows = [(0.16, 0.15, 1 if i % 10 < 3 else 0)
                    for i in range(300)]
            _history_rows(farm, rows)
            out = packet_learning.review_all(farm, now,
                                             force=True)
            self.assertEqual(out["kalshi"]["proven"], 0)
            self.assertEqual(out["kalshi"]["unproven"], 1)
            self.assertIsNone(packet_learning.active_counter(
                farm, "kalshi", 0.15))
            stored = farm.one("SELECT * FROM packet_counters "
                              "WHERE lane='kalshi'")
            self.assertEqual(stored["status"], "unproven")
            band = band_calibration(farm, "kalshi", 0.16,
                                    price=0.15, side="yes",
                                    before=now)
            self.assertIn("packet_negative", band)
            self.assertNotIn("packet_counter", band)
            # The correction moved the chance down from
            # whatever the lane's own calibration produced --
            # by the cell's measured bias, in the record.
            self.assertAlmostEqual(
                band["prob"], band["packet_negative"]["prob"],
                places=6)
            self.assertLess(band["prob"],
                            band["packet_negative"]["before"])
        finally:
            tmp.cleanup()

    def test_proven_counter_stored_recorded_and_steers(self):
        tmp, farm, _p, now = make(False)
        try:
            packets._DATA_PATH = _write_packet(
                tmp.name, [], [_cell(0.12, 0.15, n=2000)])
            _history_rows(farm, self._rows_demand_proves())
            out = packet_learning.review_all(farm, now,
                                             force=True)
            self.assertEqual(out["kalshi"]["proven"], 1)
            counter = packet_learning.active_counter(
                farm, "kalshi", 0.15)
            self.assertIsNotNone(counter)
            self.assertEqual(counter["kind"], "extra_demand")
            self.assertAlmostEqual(counter["extra_demand"],
                                   0.03)
            # The state change is in the shared adjustments
            # record, with the evidence pack.
            adj = farm.one("SELECT * FROM allocation_adjustments"
                           " WHERE platform='kalshi' AND param "
                           "LIKE 'packet_counter:%'")
            self.assertIsNotNone(adj)
            evidence = json.loads(adj["evidence"])
            self.assertEqual(evidence["verdict"]["status"],
                             "proven")
            self.assertEqual(evidence["cell"]["n"], 2000)
            # And it rides on the pick's band record.
            band = band_calibration(farm, "kalshi", 0.16,
                                    price=0.15, side="yes",
                                    before=now)
            self.assertEqual(band["packet_counter"]["kind"],
                             "extra_demand")
        finally:
            tmp.cleanup()

    def test_unrecoverable_cell_stands_down(self):
        tmp, farm, _p, now = make(False)
        try:
            packets._DATA_PATH = _write_packet(
                tmp.name, [], [_cell(0.12, 0.15, n=2000)])
            # Held-out slice: even the big-edge chances lose.
            # Demanding the shortfall cannot recover; taking
            # the raw chances loses; the proven counter is to
            # stand the cell down.
            rows = [(0.16, 0.15, 1 if i % 3 else 0)
                    for i in range(210)]
            rows += [(0.16, 0.15, 0)] * 80
            rows += [(0.25, 0.15, 0)] * 10
            _history_rows(farm, rows)
            out = packet_learning.review_all(farm, now,
                                             force=True)
            self.assertEqual(out["kalshi"]["proven"], 1)
            counter = packet_learning.active_counter(
                farm, "kalshi", 0.15)
            self.assertEqual(counter["kind"], "stand_down")
            band = band_calibration(farm, "kalshi", 0.16,
                                    price=0.15, side="yes",
                                    before=now)
            # Stood down: the chance is pulled to the price,
            # so the gap is no edge -- the same mechanical
            # effect as steering's pulled verdict.
            self.assertAlmostEqual(band["prob"], 0.15, places=6)
            self.assertEqual(band["packet_counter"]["kind"],
                             "stand_down")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
