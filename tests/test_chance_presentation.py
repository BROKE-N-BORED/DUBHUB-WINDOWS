"""Every trade shows its own chance numbers, why it bought, and
plain contract math -- from its recorded row only.  Includes the
regression test for the 2026-12-17 cross-screen contradiction: an
open Polymarket pick must appear in its lane's counts AND in the
built state's open trades for that lane, or the screens disagree."""
import json, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm import visual_data
from agent_farm.app import _chance_fields, load_state


def pick_1635_shape():
    """The shape of XP pick 1635's recorded row (values copied from
    its record; calibrated_prob was None -- never recorded)."""
    return {
        "lane": "polymarket", "side": "no", "state": "open",
        "price": 0.40, "avg_price": 0.40, "model_prob": 0.4440,
        "calibrated_prob": None, "edge": 0.0416, "expected": 2.6838,
        "dollars": 25.7536, "fee": 0.1536, "filled": 64.0,
        "contracts": 64.0,
        "numbers": json.dumps({"signal": {
            "asset": "BTC", "strike": 46000.0, "spot": 46247.10,
            "days": 0.9486, "vol_daily": 0.03486, "book_ask": 0.40}}),
    }


class ChancePresentation(unittest.TestCase):
    def test_1635_chance_line_names_all_three(self):
        f = _chance_fields(pick_1635_shape())
        self.assertIn("model said 44%", f["chance_line"])
        self.assertIn("market price said 40%", f["chance_line"])
        self.assertIn("corrected to not recorded", f["chance_line"])

    def test_1635_why_lines_from_recorded_inputs(self):
        f = _chance_fields(pick_1635_shape())
        joined = " ".join(f["why_lines"])
        self.assertIn("$46,247", joined)
        self.assertIn("$46,000", joined)
        self.assertIn("bought No at 40¢", joined)

    def test_1635_contract_math_plain(self):
        f = _chance_fields(pick_1635_shape())
        self.assertIn("64 contracts at 40¢", f["contract_line"])
        self.assertIn("pays $64", f["contract_line"])
        self.assertIn("$25.75", f["contract_line"])

    def test_recorded_corrected_chance_is_shown(self):
        row = pick_1635_shape()
        row["calibrated_prob"] = 0.3478
        f = _chance_fields(row)
        self.assertIn("corrected to 35%", f["chance_line"])

    def test_new_pick_records_all_three_chances(self):
        # XP pick 2090's recorded shape: the first Polymarket pick
        # after the calibration fix stored model, market and
        # corrected chances at decision time.
        row = {"lane": "polymarket", "side": "yes", "state": "open",
               "price": 0.289, "avg_price": 0.289, "model_prob": 0.3478,
               "calibrated_prob": 0.347793, "edge": 0.0567,
               "expected": 0.40, "dollars": 2.03738, "fee": 0.01438,
               "filled": 7.0, "contracts": 7.0,
               "numbers": json.dumps({"signal": {
                   "asset": "ETH", "strike": 1500.0, "spot": 1482.86,
                   "days": 0.7754, "vol_daily": 0.03471,
                   "book_ask": 0.289}})}
        f = _chance_fields(row)
        self.assertIn("model said 35%", f["chance_line"])
        self.assertIn("market price said 29%", f["chance_line"])
        self.assertIn("corrected to 35%", f["chance_line"])
        self.assertNotIn("not recorded", f["chance_line"])

    def test_coins_get_no_invented_percent(self):
        f = _chance_fields({"lane": "coins", "side": "long"})
        self.assertIn("No win percent", f["chance_line"])
        self.assertNotIn("model said", f["chance_line"])


class LaneConsistencyRegression(unittest.TestCase):
    """An open pick visible in Trades must be counted by its lane
    view too -- the exact contradiction Joshua hit on 2026-12-17."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        now = time.time()
        cols = ("created,lane,symbol,rule,side,state,price,model_prob,"
                "calibrated_prob,edge,dollars,contracts,numbers,reason,"
                "filled,remaining,avg_price,fee,fill_ts")
        vals = (now, "polymarket", "7747378", "poly-test", "no", "open",
                0.40, 0.444, None, 0.0416, 25.75, 64.0,
                json.dumps({"question": "Will BTC be above $46,000?"}),
                "test row", 64.0, 64.0, 0.40, 0.15, now)
        self.farm.db.execute(
            "INSERT INTO dynamic_picks(%s) VALUES(%s)"
            % (cols, ",".join("?" * len(vals))), vals)
        self.farm.db.commit()
        self.farm.set_setting("dyn_allowance", "1000")
        self.now = now

    def test_open_pick_counted_by_lane_and_listed(self):
        counts = visual_data.lane_counts(self.farm)
        state = load_state(self.farm, self.now)
        listed = [t for t in state.get("open_trades") or []
                  if t.get("lane") == "polymarket"]
        self.assertEqual(counts["polymarket"]["open"], 1)
        self.assertEqual(counts["polymarket"]["open"], len(listed))
        self.assertEqual(counts["all"]["open"],
                         len(state.get("open_trades") or []))
        self.assertTrue(listed[0]["chance_line"].startswith(
            "Chance to win: model said 44%"))


if __name__ == "__main__":
    unittest.main()
