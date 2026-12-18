"""2026-12-16 22:58 live discrepancy: Kalshi said 2 open when the
open picks were LTC + 2 Polymarket; hourly candles called stale by
a flat 1-hour bound; keeper 19 picks behind on a 15-minute cadence.
Isolated fixtures, no network, no invented live rows."""
import os, tempfile, time, unittest
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from agent_farm.core import Farm
from agent_farm.plain import lane_health
from agent_farm.records import RecordsKeeper, dirty_pick_ids
from agent_farm import watcher

class Case(unittest.TestCase):
    def setUp(self):
        self.farm = Farm(Path(tempfile.mkdtemp(prefix="dubhub-live-")))
        self.now = time.time()
    def pick(self, lane, symbol, state="open"):
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,side,"
                     "state,dollars,reason) VALUES(?,?,?,?,?,?,?)",
                     (self.now-60, lane, symbol, "yes", state, 20, "t"))

class LaneCounts(Case):
    def test_polymarket_never_counts_as_kalshi(self):
        self.pick("coins","LTC-USD"); self.pick("polymarket","1")
        self.pick("polymarket","2")
        self.farm.ex("INSERT INTO spot_campaigns(product,state,started,"
                     "last_ts,book) VALUES('LTC-USD','ACTIVE',?,?,?)",
                     (self.now-60,self.now-60,"spot")) if False else None
        out = self.farm.trading.open_trades()
        self.assertEqual(out["kalshi"], 0)
        self.assertEqual(out["polymarket"], 2)
        text = str(lane_health(self.farm, self.now))
        self.assertNotIn("2 open fake trades", text)

class Candles(Case):
    def test_newest_closed_hourly_candle_is_not_stale(self):
        hour = int(self.now//3600*3600)
        self.farm.ex("INSERT OR REPLACE INTO spot_candles VALUES"
                     "('BTC-USD',?,1,1,1,1,1)", (hour-3600,))
        h = RecordsKeeper(self.farm).data_health(hour+3500)
        self.assertNotIn("spot_candles", h["stale_tables"])
        h2 = RecordsKeeper(self.farm).data_health(hour+3*3600)
        self.assertIn("spot_candles", h2["stale_tables"])

class Keeper(Case):
    def test_cadence_and_catchup_converges(self):
        self.assertLessEqual(watcher.RECORDS_SECONDS, 180)
        for i in range(19):
            self.pick("kalshi", "T%d"%i, state="refused")
        self.assertEqual(len(dirty_pick_ids(self.farm.db)), 19)
        out = RecordsKeeper(self.farm).sync_trade_records(self.now)
        self.assertEqual(out["left"], 0)
        self.assertEqual(len(dirty_pick_ids(self.farm.db)), 0)
if __name__ == "__main__":
    unittest.main()
