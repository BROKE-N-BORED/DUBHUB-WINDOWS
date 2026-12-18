"""Band calibration corrects the model itself; accuracy and
error diagnosis report the graded record.  Offline, synthetic
graded history only -- no provider request, no fabricated XP row."""
import sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm import learning as L


class BandCalibration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.now = time.time()
        # 60 graded history chances in the 20-30% band, only 3 won:
        # a cheap-longshot pattern the raw model keeps overrating.
        cols = ("ticker,timeframe,ts,outcome_ts,seconds_left,bucket,"
                "predicted_up,outcome_up")
        rows = [("T%d" % i, "15m", self.now - 10000 + i * 10,
                 self.now - 5000 + i * 10, 600, "10-15m left",
                 0.25, 1 if i < 3 else 0) for i in range(60)]
        # 40 graded chances in the 70-80% band, 30 won: about right.
        rows += [("U%d" % i, "15m", self.now - 9000 + i * 10,
                  self.now - 4000 + i * 10, 600, "10-15m left",
                  0.75, 1 if i < 30 else 0) for i in range(40)]
        self.farm.db.executemany(
            "INSERT INTO kalshi_history_calibration(%s) "
            "VALUES(?,?,?,?,?,?,?,?)" % cols, rows)
        self.farm.db.commit()

    def test_overconfident_band_corrects_probability_down(self):
        band = L.band_calibration(self.farm, "kalshi", 0.25,
                                  before=self.now)
        self.assertEqual(band["n"], 60)
        self.assertLess(band["prob"], 0.20)
        self.assertLess(band["prob"], band["raw"])

    def test_two_bands_get_different_corrections(self):
        cheap = L.band_calibration(self.farm, "kalshi", 0.25,
                                   before=self.now)
        strong = L.band_calibration(self.farm, "kalshi", 0.75,
                                     before=self.now)
        self.assertNotEqual(round(cheap["prob"], 3),
                            round(strong["prob"], 3))
        self.assertGreater(strong["prob"], cheap["prob"])

    def test_no_side_uses_its_own_band(self):
        # A 25% No chance lives in the 20-30% band of No chances:
        # the samples are the Up chances at 70-80%, turned around.
        band = L.band_calibration(self.farm, "kalshi", 0.25,
                                  side="no", before=self.now)
        self.assertEqual(band["band"], "20-30%")
        self.assertEqual(band["n"], 40)
        # Those Up chances won 75%, so No won 25%: about right,
        # the corrected chance stays near the model's own.
        self.assertAlmostEqual(band["actual"], 0.25, places=2)
        self.assertAlmostEqual(band["prob"], 0.25, delta=0.03)

    def test_no_lookahead_future_outcomes_do_not_teach(self):
        band = L.band_calibration(self.farm, "kalshi", 0.25,
                                  before=self.now - 20000)
        self.assertEqual(band["n"], 0)
        self.assertEqual(band["prob"], band["raw"])

    def test_accuracy_report_names_overconfidence(self):
        rep = L.accuracy_report(self.farm, self.now)
        text = " ".join(rep["plain_lines"])
        self.assertIn("Overconfident", text)
        self.assertIn("20-30%", text)

    def test_loss_changes_next_similar_pick_before_it_trades(self):
        # One more graded loss in the band, known before the pick:
        # the corrected chance for the next similar pick drops.
        before = L.band_calibration(self.farm, "kalshi", 0.25,
                                    before=self.now)
        self.farm.db.executemany(
            "INSERT INTO kalshi_history_calibration(ticker,timeframe,"
            "ts,outcome_ts,seconds_left,bucket,predicted_up,outcome_up) "
            "VALUES(?,?,?,?,?,?,?,?)",
            [("V%d" % i, "15m", self.now - 3000 + i * 10,
              self.now - 2000 + i * 10, 600, "10-15m left", 0.25, 0)
             for i in range(20)])
        self.farm.db.commit()
        after = L.band_calibration(self.farm, "kalshi", 0.25,
                                   before=self.now + 100)
        self.assertLess(after["prob"], before["prob"])


class Diagnosis(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)

    def _pick(self, **kw):
        row = {"state": "settled", "pnl": -1.0, "fee": 0.1,
               "exit_fee": 0.0, "model_prob": 0.5, "price": 0.4,
               "terminal_reason": "settled",
               "numbers": "{}", "shadow_result": None}
        row.update(kw)
        return row

    def test_fees_ate_it(self):
        causes = L.diagnose_trade(self.farm, self._pick(
            pnl=-0.05, fee=0.30, model_prob=0.42))
        self.assertIn("fees ate it", causes)

    def test_overconfident_and_wrong_direction(self):
        causes = L.diagnose_trade(self.farm, self._pick(
            pnl=-5.0, fee=0.3, model_prob=0.30, price=0.10))
        self.assertIn("model overconfident at this price", causes)
        self.assertIn("wrong direction -- held to the end and lost",
                      causes)

    def test_sold_too_early(self):
        causes = L.diagnose_trade(self.farm, self._pick(
            pnl=-2.0, fee=0.2, model_prob=0.45,
            terminal_reason="sold_by_plan",
            shadow_result="would have won"))
        self.assertIn("sold too early -- it went on to win", causes)

    def test_thin_record_says_so(self):
        causes = L.diagnose_trade(self.farm, self._pick(
            model_prob=None, numbers="", terminal_reason=""))
        self.assertEqual(causes, ["not enough record to say"])


if __name__ == "__main__":
    unittest.main()
