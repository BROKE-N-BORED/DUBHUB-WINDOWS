"""Per-trade settings + Records Keeper learning loop. Offline."""
import json, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from tests.test_dynamic_picks import cand
from agent_farm.core import Farm
from agent_farm.picks import allocate
from agent_farm.visual_data import load_learning

class Loop(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.farm=Farm(Path(self.tmp.name)/"data"); self.addCleanup(self.farm.close)
        qualify_test_strategies(self.farm); self.p=self.farm.trading.picks
        self.p.save_settings({"allowance":"1000"}); self.p.set_enabled(True)
        # Legacy globals in DB must never govern a new pick.
        for k,v in (("dyn_per_trade","5"),("dyn_exposure","6"),("dyn_correlation","7"),("dyn_trade_loss_pct","1"),("dyn_profit_pct","1")):
            self.farm.set_setting(k,v)
        self.now=time.time()
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0.  Seed the
        # record the worker reads for the "Rule" family --
        # settled picks at +$0.50 a dollar after fees -- in
        # this throwaway database only.  The loop test's own
        # first pick then settles as a loss INSIDE that record,
        # which is exactly what moves the next pick's size
        # down (the record's lower bound falls), as asserted.
        for i in range(20):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,"
                "rule,side,state,dollars,pnl) VALUES(?,?,?,?,"
                "?,?,?,?)",
                (self.now-100000+i,"kalshi","SEED-Rule","Rule",
                 "yes","settled",10.0,5.0))
    def test_two_real_picks_different_own_settings(self):
        a=allocate([cand()],{"allowance":1000},cash=1000)[0]
        b=allocate([cand(symbol="W2",group_key="g2",price=.62,calibrated_prob=.78,spread=.04,uncertainty=.09,liquidity=300,seconds_left=240)],{"allowance":1000},cash=1000)[0]
        self.assertGreater(a["dollars"],5); self.assertGreater(b["dollars"],0)
        self.assertNotEqual(a["dollars"],b["dollars"])
        pa,pb=self.p._plan(a,{}),self.p._plan(b,{})
        self.assertNotEqual((pa["stop_loss_pct"],pa["profit_pct"]),(pb["stop_loss_pct"],pb["profit_pct"]))
        self.assertIn("this trade only",pa["settings_source"])
    def test_record_to_learning_to_next_pick_end_to_end(self):
        first=self.p.evaluate([cand()],self.now)[0]
        self.assertGreater(first["dollars"],0)
        row=self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",(first["id"],))
        contracts=int(first["contracts"])
        self.farm.ex("UPDATE dynamic_picks SET state='open',filled=?,remaining=?,avg_price=.40,fee=.50,fill_ts=? WHERE id=?",(contracts,contracts,self.now+10,first["id"]))
        self.p._role(first["id"],"Paper Execution","pass","Real book fill in test fixture.",{"filled":contracts,"fee":.50,"book_ask":.40},self.now+10)
        self.farm.ex("INSERT OR REPLACE INTO kalshi_windows(ticker,result,close_ts) VALUES('W1','no',?)",(self.now+600,))
        self.assertEqual(self.p.grade(self.now+700),1)
        records=self.farm.q("SELECT * FROM trade_records WHERE pick_id=? ORDER BY seq",(first["id"],))
        kinds={r["kind"] for r in records}
        self.assertTrue({"data","keeper","role","plan","pick"}<=kinds)
        self.assertTrue(self.farm.one("SELECT * FROM trade_keepers WHERE pick_id=?",(first["id"],)))
        index=self.farm.one("SELECT * FROM trade_record_index WHERE pick_id=?",(first["id"],))
        self.assertEqual(index["entry_count"],len(records)); self.assertLess(index["pnl"],0)
        hashes=[r["hash"] for r in records]
        nxt=self.p.evaluate([cand(symbol="W2",group_key="g2")],self.now+800)[0]
        self.assertGreater(nxt["dollars"],0); self.assertLess(nxt["dollars"],first["dollars"])
        n=json.loads(self.farm.one("SELECT numbers FROM dynamic_picks WHERE id=?",(nxt["id"],))["numbers"])
        self.assertGreater(n["min_edge"],.05); self.assertLess(n["learning_factor"],1)
        trail=n["learning_trail"]
        self.assertEqual(trail["records_reviewed"][0]["pick_id"],first["id"])
        self.assertGreater(trail["records_reviewed"][0]["crew_decisions"],10)
        plan1=json.loads(row["plan"]); plan2=json.loads(self.farm.one("SELECT plan FROM dynamic_picks WHERE id=?",(nxt["id"],))["plan"])
        self.assertLess(plan2["stop_loss_pct"],plan1["stop_loss_pct"])
        self.assertEqual(plan2["own_settings"]["learning_trail"]["records_reviewed"][0]["pick_id"],first["id"])
        # Main keeper indexing/learning never overwrote evidence.
        self.assertEqual([r["hash"] for r in self.farm.q("SELECT hash FROM trade_records WHERE pick_id=? ORDER BY seq",(first["id"],))],hashes)
        text=load_learning(self.farm,self.now+900)["trades"][0]["correction"]
        for word in ("Record reviewed","Pattern:","Correction:","Next pick affected:","Result since:"):
            self.assertIn(word,text)
if __name__=="__main__": unittest.main()
