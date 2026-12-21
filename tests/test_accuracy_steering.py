"""Own-past accuracy tracking + band steering (2026-12-18).

The failure these tests pin down: wins and losses cancelling
out because the learning corrections never changed what got
bought.  Steering must be real: a band whose graded record
shows the model's calls running at/below the price gets its
next corrected chance pulled TO the price (gap = no edge), a
band that has beaten the price keeps its gap, verdicts are
computed only from chances graded before the pick (no
lookahead), and one platform's record never judges another's.

Offline, synthetic graded records only -- no provider request,
no fabricated XP row."""
import sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm import accuracy as A
from agent_farm import learning as L


def _farm(case):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    farm = Farm(Path(tmp.name) / "data")
    case.addCleanup(farm.close)
    return farm


def _pick(farm, lane, i, model, price, won, side="yes", t0=0,
          pnl=None, dollars=10.0):
    """One settled own pick in the record.  Wins are decided by
    the pnl sign fallback (no window/signal tables here), which
    is the same fallback the live record uses when no market
    result row exists."""
    created = t0 + i * 100.0
    if pnl is None:
        pnl = 2.0 if won else -1.0
    farm.db.execute(
        "INSERT INTO dynamic_picks(created,lane,symbol,side,"
        "state,price,model_prob,calibrated_prob,pnl,dollars,"
        "outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (created, lane, "M%d" % i, side, "settled", price,
         model, model, pnl, dollars, created + 50.0))
    farm.db.commit()


class PulledBand(unittest.TestCase):
    """(a) A losing band: the model's 20-30% calls won 10%
    against a 16% price -- its next corrected chance is pulled
    to the price and the record says so."""

    def setUp(self):
        self.farm = _farm(self)
        self.now = time.time()
        t0 = self.now - 100000
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.25, 0.16,
                  won=1 if i >= 18 else 0, t0=t0)

    def test_chance_pulled_to_price(self):
        band = L.band_calibration(self.farm, "kalshi", 0.26,
                                  price=0.16, side="yes",
                                  before=self.now)
        self.assertEqual(band["prob"], 0.16)
        self.assertEqual(band["steering"]["verdict"], "pulled")
        self.assertIn("own record", band["steering"]["sources"])

    def test_pick_record_says_so(self):
        band = L.band_calibration(self.farm, "kalshi", 0.26,
                                  price=0.16, side="yes",
                                  before=self.now)
        self.assertIn("Model pulled to price",
                      band["plain"])
        self.assertIn("at/below the price", band["plain"])
        # 20 own graded chances + the packet cell that
        # corroborates (v3's Kalshi 15-minute cell for this
        # band, 578 measured chances) = 598 graded chances in
        # the verdict's own words.
        self.assertIn("598 graded", band["plain"])
        # And on the trade detail the phone and PC both paint:
        # the steering sentence is inside the why lines.
        import json as _json
        from agent_farm.app import _chance_fields
        row = {"lane": "kalshi", "side": "yes", "price": 0.16,
               "model_prob": 0.26,
               "calibrated_prob": band["prob"],
               "numbers": _json.dumps({"band_calibration": band})}
        fields = _chance_fields(row)
        self.assertTrue(any("pulled to price" in line
                            for line in fields["why_lines"]))


class TrustedBand(unittest.TestCase):
    """(b) A winning band: 20-30% calls won half the time
    against a 21% price -- the gap is kept, not pulled."""

    def setUp(self):
        self.farm = _farm(self)
        self.now = time.time()
        t0 = self.now - 100000
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.26, 0.21,
                  won=1 if i % 2 == 0 else 0, t0=t0)

    def test_gap_kept(self):
        band = L.band_calibration(self.farm, "kalshi", 0.26,
                                  price=0.21, side="yes",
                                  before=self.now)
        self.assertEqual(band["steering"]["verdict"], "trusted")
        self.assertGreater(band["prob"], 0.21)
        self.assertIn("gap kept", band["plain"])


class NoLookahead(unittest.TestCase):
    """(c) The same band judged at two moments: trusted on the
    early record, pulled once the later losses are graded --
    and a verdict at a moment uses only what was graded
    before it."""

    def setUp(self):
        self.farm = _farm(self)
        self.t0 = 1000000.0
        # First 20: model 26% at a 16% price, 8 won -- the gap
        # was real on this record (trusted).
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.26, 0.16,
                  won=1 if i < 8 else 0, t0=self.t0)
        # Next 40: the same band collapses -- none won, so the
        # whole record now runs at/below the price (pulled).
        for i in range(20, 60):
            _pick(self.farm, "kalshi", i, 0.26, 0.16,
                  won=0, t0=self.t0)
        self.mid = self.t0 + 2000.0    # first 20 graded by now
        self.end = self.t0 + 10000.0   # all 60 graded by now

    def test_verdict_uses_only_what_was_graded_before(self):
        early = A.band_verdict(self.farm, "kalshi", "20-30%",
                               side="yes", price=0.16,
                               before=self.mid)
        self.assertEqual(early["verdict"], "trusted")
        late = A.band_verdict(self.farm, "kalshi", "20-30%",
                              side="yes", price=0.16,
                              before=self.end)
        self.assertEqual(late["verdict"], "pulled")
        before_any = A.band_verdict(self.farm, "kalshi",
                                    "20-30%", side="yes",
                                    price=0.16,
                                    before=self.t0 - 1)
        self.assertEqual(before_any["verdict"], "thin")


class PlatformIsolation(unittest.TestCase):
    """(d) Kalshi's losing 20-30% band pulls Kalshi only;
    Polymarket's winning record in the same band is judged on
    Polymarket's own chances and keeps its gap."""

    def setUp(self):
        self.farm = _farm(self)
        self.now = time.time()
        t0 = self.now - 100000
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.25, 0.16,
                  won=1 if i >= 18 else 0, t0=t0)
        for i in range(12):
            _pick(self.farm, "polymarket", 100 + i, 0.26, 0.16,
                  won=1 if i % 2 == 0 else 0, t0=t0)

    def test_each_platform_judged_on_its_own_record(self):
        kal = L.band_calibration(self.farm, "kalshi", 0.26,
                                 price=0.16, side="yes",
                                 before=self.now)
        poly = L.band_calibration(self.farm, "polymarket", 0.26,
                                  price=0.16, side="yes",
                                  before=self.now)
        self.assertEqual(kal["steering"]["verdict"], "pulled")
        self.assertEqual(kal["prob"], 0.16)
        self.assertNotEqual(poly.get("steering", {})
                            .get("verdict"), "pulled")
        # v2.4.2 merge: with the v2 packets wired live, the
        # packet layer also speaks for Polymarket here -- the
        # steering 7-day fit and a negative Becker cell (prices
        # in its band ran ahead of what actually happened) both
        # correct the number, each on its own record in the band
        # dict. The isolation this test exists for is the
        # own-record verdict above: Polymarket's gap is kept,
        # Kalshi's pull does not touch it. Under the v1 packets
        # this asserted prob > 0.16; that was a property of the
        # v1 data, not of the isolation.
        self.assertIn("packet_negative", poly)
        self.assertLess(poly["prob"], 0.16)
        self.assertIn("gap kept", poly["plain"])


class Tracking(unittest.TestCase):
    def setUp(self):
        self.farm = _farm(self)
        self.now = time.time()
        t0 = self.now - 100000
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.25, 0.16,
                  won=1 if i >= 18 else 0, t0=t0)

    def test_early_recent_split_and_cards(self):
        t = A.binary_tracking(self.farm, "kalshi", self.now)
        self.assertEqual(t["own_n"], 20)
        self.assertIsNotNone(t["early"])
        self.assertIsNotNone(t["recent"])
        self.assertEqual(t["early"]["model"]["n"], 10)
        self.assertEqual(t["recent"]["model"]["n"], 10)
        cards = A.tracking_cards(self.farm, self.now)
        self.assertEqual([c["lane"] for c in cards],
                         ["kalshi", "polymarket", "coins"])
        kal = cards[0]
        self.assertTrue(any("Early self" in line
                            for line in kal["lines"]))
        self.assertTrue(any("Recent self" in line
                            for line in kal["lines"]))
        self.assertTrue(any("Honesty check" in line
                            for line in kal["lines"]))

    def test_results_since(self):
        text = A.results_since(self.farm, "kalshi",
                               self.now - 100000 - 1, self.now)
        self.assertIn("Since this change:", text)
        self.assertIn("20 graded chances", text)
        none = A.results_since(self.farm, "kalshi", self.now,
                               self.now)
        self.assertIn("no new graded chances", none)


class CoinsTracking(unittest.TestCase):
    def test_campaigns_early_vs_recent(self):
        farm = _farm(self)
        now = time.time()
        for i in range(6):
            farm.db.execute(
                "INSERT INTO spot_campaigns(book,product,"
                "strategy,state,start_money,realized,started) "
                "VALUES('spot-paper','BTC-USD','CYCLE_GRID',"
                "'CLOSED',100.0,?,?)",
                (-5.0 if i < 3 else 4.0, now - 10000 + i * 100))
        farm.db.commit()
        t = A.coins_tracking(farm, now)
        self.assertEqual(t["n"], 6)
        self.assertEqual(t["trend"], "better")
        self.assertAlmostEqual(t["early"]["avg_ret"], -0.05)
        self.assertAlmostEqual(t["recent"]["avg_ret"], 0.04)


class Replay(unittest.TestCase):
    """The before/after measurement on a recorded record: the
    losing band's later picks would have been pulled, and the
    steered shape is less bad than the actual one."""

    def setUp(self):
        self.farm = _farm(self)
        self.now = time.time()
        t0 = self.now - 100000
        for i in range(20):
            _pick(self.farm, "kalshi", i, 0.25, 0.16,
                  won=1 if i >= 18 else 0, t0=t0)

    def test_replay_pulls_the_losing_bands_later_picks(self):
        rep = A.steering_replay(self.farm, self.now)
        kal = rep["platforms"]["kalshi"]
        self.assertEqual(kal["judged"], 20)
        self.assertGreaterEqual(kal["pulled"], 5)
        self.assertEqual(kal["actual"]["net"], -14.0)
        self.assertGreater(kal["steered"]["net"],
                           kal["actual"]["net"])
        self.assertIn("Measurement on the recorded record",
                      rep["label"])


class ThinRecordChangesNothing(unittest.TestCase):
    def test_no_steering_without_evidence(self):
        farm = _farm(self)
        now = time.time()
        band = L.band_calibration(farm, "kalshi", 0.55,
                                  price=0.45, side="yes",
                                  before=now)
        self.assertNotIn("steering", band)
        # Steering needs the lane's own graded record, and
        # there is none -- that is this test's subject, and it
        # still holds.  The one thing that DOES move the
        # number is the shipped packet record: the real cell
        # this price falls in (v3's Kalshi 15-minute cell:
        # 501 measured chances, won 42.3% against 44.5c
        # average prices) is negative evidence, and since
        # 2026-12-19 negative packet evidence is learned
        # from, not gated away (packet_learning.py).  The
        # chance equals the raw number corrected down by
        # exactly that cell's measured bias, with the record
        # attached.  (The 0.16 probe this test used before
        # v2.4.4 now lands in a v3 cell measured at +0.0019
        # bias -- no negative evidence wins there, so nothing
        # corrects; positive data is never touched.)
        self.assertIn("packet_negative", band)
        self.assertEqual(band["prob"],
                         band["packet_negative"]["prob"])
        self.assertLess(band["prob"], 0.55)
        self.assertEqual(band["packet_negative"]["cell"]["n"],
                         501)


if __name__ == "__main__":
    unittest.main()
