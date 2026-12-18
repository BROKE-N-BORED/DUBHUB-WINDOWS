"""Cross-lane wiring: same cycle, ranker, learning, heartbeat. Offline."""
import tempfile, time, unittest
from pathlib import Path
from agent_farm.core import Farm
from agent_farm.plain import heartbeat_from_db, money_lanes, search_everything, swarm_plain

class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.farm=Farm(Path(self.tmp.name)/"data")
        self.now=time.time()
    def tearDown(self): self.tmp.cleanup()
    def test_cycle_records_swarm_and_watcher_no_provider(self):
        r=self.farm.trading.recording_poll(now=self.now)  # all off by default
        self.assertTrue(self.farm.q("SELECT id FROM swarm_jobs"))
        self.assertTrue(self.farm.one("SELECT * FROM lane_heartbeat WHERE lane='watcher'"))
        self.assertNotIn("Cycle bookkeeping", " ".join(r.errors))
    def test_ranker_in_live_evaluate_and_approved_learning(self):
        seen=[]
        orig=self.farm.trading.picks.ranked_portfolio
        self.farm.trading.picks.ranked_portfolio=lambda c,now=None:(seen.append(c),orig(c,now))[1]
        self.farm.trading.picks.evaluate([{"lane":"coins","symbol":"BTC-USD","shadow_only":"benched"}],self.now)
        self.assertTrue(seen)
        from agent_farm.dreaming import SCHEMA
        self.farm.db.executescript(SCHEMA)
        self.farm.ex("INSERT INTO dreaming_approved VALUES('x',?,'coins','1h','extra_edge',0.01,'','')",(self.now,))
        out=self.farm.trading.picks._learning({"lane":"coins","rule":"Coin scanner","timeframe":"1h"},self.now+1)
        # Coin units, bounded once: the approved 0.01 is recorded,
        # the applied coin bar caps at 0.0025 (2026-12-17).
        self.assertAlmostEqual(out["approved_learning"]["extra_edge"],0.01)
        self.assertAlmostEqual(out["learning_extra_edge"],0.0025)
    def test_heartbeat_money_search_org(self):
        h=heartbeat_from_db(self.farm,self.now)
        for k in ("money_truth","farm_full","data_health","money_board","books"): self.assertIn(k,h)
        self.assertEqual(len(money_lanes(self.farm,self.now)),5)
        self.assertTrue(swarm_plain(self.farm)["available"])
        self.assertIsInstance(search_everything(self.farm,"BTC"),list)
if __name__=="__main__": unittest.main()
