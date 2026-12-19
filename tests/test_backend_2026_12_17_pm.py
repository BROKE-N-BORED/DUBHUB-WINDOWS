"""Backend regressions 2026-12-17. Offline, paper only."""
import json, sys, tempfile, threading, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.money import start_fake_money, vault_status
from agent_farm.picks import allocate, dynamic_timing
from agent_farm import ev, shadow, polymarket

NOW = 1797523200.0  # fixed

class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.f = Farm(Path(self.tmp.name)/"data"); self.addCleanup(self.f.close)
        start_fake_money(self.f, 1000, start_watcher=False, now=NOW-86400)
        shadow.ensure_schema(self.f)
    def pick(self, **kw):
        d = dict(created=NOW-3600,lane="kalshi",symbol="W1",rule="R",side="yes",
                 group_key="g",state="settled",price=.5,edge=.05,dollars=10.,
                 contracts=20,filled=20,remaining=0,avg_price=.5,fee=0.,
                 numbers=json.dumps({"timeframe":"15m","timeframe_seconds":900,
                                     "seconds_left":600}),
                 plan="{}",reason="t",pnl=0.,vault=0.,outcome_ts=NOW-60)
        d.update(kw)
        return self.f.ex("INSERT INTO dynamic_picks(%s) VALUES(%s)" %
                         (",".join(d), ",".join("?"*len(d))), tuple(d.values()))

class TimingVaultSizing(Case):
    def test_late_good_trade_no_invented_minutes(self):
        t = dynamic_timing({"seconds_left":11,"timeframe_seconds":900,
                            "price":.4,"spread":.01,"liquidity":1000,
                            "uncertainty":.02,"poll_cadence_seconds":60})
        self.assertEqual(t["latest_safe_entry_seconds"], 0)
        self.assertGreater(t["size_factor"], 0)
        self.assertIsNone(polymarket.horizon_reason(3.0))
        self.assertIsNone(polymarket.horizon_reason(0.1))
        self.assertTrue(polymarket.horizon_reason(0))
    def test_vault_unchosen_and_zero(self):
        # Corrected setup (2026-12-19): starting fake money
        # chooses Joshua's 75% at setup, origin recorded.
        v = vault_status(self.f)
        self.assertTrue(v["sweeps_on"])
        self.assertEqual(v["effective_pct"],75)
        self.assertEqual(v["pct_origin"],"joshua")
        self.assertTrue(v["chosen"])
        # A stored percent with no choice behind it (the
        # pre-fix install state) still sweeps nothing.
        self.f.set_setting("vault_pct_chosen","")
        self.f.set_setting("vault_pct_origin","")
        self.f.set_setting("dyn_vault_pct","25")  # old code-written
        v = vault_status(self.f); self.assertEqual(v["effective_pct"],0)
        self.assertEqual(v["stored_pct"],25)
        self.assertFalse(v["sweeps_on"])
        # A chosen 0% is a real choice, recorded as one:
        # sweeps off by choice, not by absence.
        self.f.trading.picks.save_settings({"vault_pct":"0"})
        v = vault_status(self.f)
        self.assertTrue(v["chosen"])
        self.assertFalse(v["sweeps_on"])
        self.assertTrue(v["off_by_choice"])
    def test_earned_sizing(self):
        base=dict(lane="kalshi",symbol="W",group_key="g",price=.4,calibrated_prob=.65,edge=.2,liquidity=10000,spread=.01,seconds_left=600,timeframe_seconds=900,evidence_class="positive_evidence")
        small=allocate([dict(base,evidence_n=0)],{"allowance":1000})[0]["dollars"]
        big=allocate([dict(base,evidence_n=200)],{"allowance":1000})[0]["dollars"]
        self.assertGreater(big,small); self.assertFalse(hasattr(ev,"DEFAULTS"))
    def test_no_global_caps_after_losses(self):
        for i in range(20): self.pick(symbol="L%d"%i,pnl=-10)
        limits=self.f.trading.picks.effective_limits()
        self.assertEqual(limits["bounds_mode"],"per_trade")
        self.assertTrue(all(limits[k] is None for k in ("per_trade","exposure","correlation","trade_loss_pct","profit_pct")))

class Learning(Case):
    def test_one_loss_changes_next_pick_once_bounded(self):
        c = {"lane":"kalshi","rule":"R","timeframe":"15m",
             "timeframe_seconds":900,"price":.5,"side":"yes","symbol":"W2"}
        before = self.f.trading.picks._learning(c, NOW)
        self.pick(pnl=-10)
        after = self.f.trading.picks._learning(c, NOW)
        self.assertLess(after["learning_factor"], before["learning_factor"])
        self.assertGreater(after["learning_extra_edge"], 0)
        self.assertLessEqual(after["learning_extra_edge"], .05)
    def test_band_calibration_independent_market(self):
        rows = [{"ticker":"A","market":"BTC","timeframe":"15m","bucket":b,
                 "source":"live picks","ts":NOW-1000+i,"predicted_up":.72,
                 "outcome_up":0,"outcome_ts":NOW-100}
                for i,b in enumerate(("a","b","c"))]
        self.f.trading.calibration_records = lambda *a, **k: rows
        out = self.f.trading.calibrated_probability(
            .72, timeframe="15m", seconds_left=600, now=NOW)
        self.assertEqual(out["markets"],1); self.assertLess(out["calibrated_prob"],.72)
        self.assertEqual(out["probability_band"],"70-80%")

class Lanes(Case):
    def test_daily_fetch_normal_ledgered(self):
        calls=[]
        def getter(url):
            calls.append(url)
            day = int(NOW//86400)*86400
            return [[(day-86400)*1000,"1","2",".5","1.5","10"]]
        out = shadow.refresh_daily_one(self.f, NOW, getter=getter)
        self.assertTrue(out["ran"]); self.assertEqual(len(calls),1)
        self.assertEqual(out["bars"],1)
    def test_shadow_judged_bar_at_fill(self):
        r={"dollars":50,"numbers":json.dumps({"judged_edge_bar":.20}),"plan":"{}"}
        s={"id":1,"fill_price":.5,"model_prob":.60,"decision_ts":NOW-60,
           "fill_ts":NOW-30,"signal_ts":NOW+600,"decision_price":.5,
           "numbers":json.dumps({"fill_ask_qty":100})}
        self.assertIn("why", shadow._kalshi_paper_fill(r,s))
        r["numbers"]=json.dumps({"judged_edge_bar":.03})
        self.assertNotIn("why", shadow._kalshi_paper_fill(r,s))
    def test_shadow_partial_settlement(self):
        sid=self.f.ex("INSERT INTO shadow_picks(variant_id,lane,symbol,side,signal_ts,decision_ts,state,source,decision_price,fill_ts,fill_price,quantity,dollars,fee,exit_price,numbers,reason,created,updated) VALUES('v','kalshi','W1','yes',?,?, 'closed','x',.5,?,?,20,10,0,1,'{}','t',?,?)",
                      (NOW,NOW-900,NOW-800,.5,NOW-900,NOW))
        pid=self.pick(lane="shadow-kalshi",state="open",external_id=sid,
                      remaining=10,pnl=2.0,exit_fee=.10,exit_proceeds=7.0)
        shadow.sync_shadow_paper(self.f,NOW)
        r=self.f.one("SELECT * FROM dynamic_picks WHERE id=?",(pid,))
        self.assertEqual(r["pnl"],7.0)  # +2 partial +10 payout -5 remaining cost
        self.assertEqual(r["exit_fee"],.10)
    def test_coin_timeframe_uses_trade_costs(self):
        cfg=self.f.spot.settings()
        rows=[{"granularity":900,"label":"15 minutes","move_pct":3,
               "volatility_pct":.3,"candles":200,"fees_clear":1,"spread_pct":.02},
              {"granularity":3600,"label":"1 hour","move_pct":3,
               "volatility_pct":1.2,"candles":200,"fees_clear":1,"spread_pct":.02}]
        self.assertEqual(self.f.spot.choose_timeframe(rows,cfg)["granularity"],3600)
    def test_polymarket_model_with_daily_bars(self):
        day=int(NOW//86400)*86400
        self.f.ex("INSERT INTO spot_scans(ts,product,state,passed,price,bid,ask,spread_pct,volume_usd,atr_pct,score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (NOW-60,"BTC-USD","UPTREND",1,100000,99990,100010,.02,1e8,1,1,"passes","{}"))
        for i in range(65):
            c=100000*(1+.01*((i%5)-2))
            self.f.ex("INSERT INTO shadow_daily_candles VALUES(?,?,?,?,?,?,?,?)",
                      (shadow.COIN_SOURCE,"BTC",day-(65-i)*86400,c,c,c,c,1))
        lane=polymarket.PolymarketLane(self.f)
        coin,why=lane._coin_data("BTC",NOW,{})
        self.assertIsNotNone(coin,why)
        self.assertIsNotNone(polymarket.model_probability(
            "above",coin["spot"],90000,coin["vol_daily"],3))

class Concurrency(Case):
    def test_direct_db_execute_waits_for_lock(self):
        done=[]
        with self.f.lock:
            t=threading.Thread(target=lambda: done.append(
                self.f.db.execute("SELECT 1").fetchone()[0])); t.start()
            t.join(.2); self.assertEqual(done,[])
        t.join(2); self.assertEqual(done,[1])
    def test_duplicate_cycle_claim(self):
        tr=self.f.trading
        tr._arbitrage_cycle=lambda *a: {}
        tr._continuous_coins=lambda *a,**k: {}
        tr._record_integrated_cycle=lambda *a: None
        self.f.set_setting("trading_recording","0")
        import agent_farm.shadow as sh
        old=sh.shadow_cycle; sh.shadow_cycle=lambda *a,**k: {}
        try:
            tr.recording_poll(NOW); second=tr.recording_poll(NOW+10)
        finally: sh.shadow_cycle=old
        self.assertIn("already claimed",second.skipped)
    def test_history_split(self):
        tr=self.f.trading; seen={}
        tr._busy_kalshi=lambda: False
        def fifteen(now,max_kalshi_requests,budget_seconds):
            seen["15"]=max_kalshi_requests
            return {"kalshi_requests":max_kalshi_requests,"paused":False,
                    "budget":False,"error":"","up_to_date":False,"detail":"15"}
        tr.history_15m_slice=fifteen
        tr.history.backfill_slice=lambda now,max_kalshi_requests,budget_seconds,**k: (
            seen.update(other=max_kalshi_requests) or
            {"kalshi_requests":max_kalshi_requests,"detail":"other","error":""})
        tr.history_due_slice(now=NOW,max_kalshi_requests=4)
        self.assertEqual(seen,{"15":2,"other":2})

if __name__=="__main__": unittest.main()
