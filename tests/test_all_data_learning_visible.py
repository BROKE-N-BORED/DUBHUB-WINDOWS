import json, tempfile, time, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path.home()/"workspace/agent-farm"))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.picks import MAIN_RULE
LIMITS={"allowance":"1000","per_trade":"200","exposure":"400","trade_loss_pct":"35","profit_pct":"40","correlation":"150","vault_pct":"25"}
def cand(**kw):
 c={"lane":"kalshi","symbol":"W1","rule":MAIN_RULE,"side":"yes","group_key":"g1","price":0.10,"model_prob":0.25,"calibrated_prob":0.20,"edge":0.10,"min_edge":0.0,"calibrated_edge":0.09,"uncertainty":0.02,"evidence_n":200,"liquidity":10000,"spread":0.01,"age_seconds":5,"feeds":3,"market_state":"15m window","asset":"BTC","timeframe":"15m","timeframe_seconds":900,"seconds_left":600}
 c.update(kw); return c

def make(hist):
    tmp = tempfile.TemporaryDirectory()
    farm = Farm(Path(tmp.name) / "data"); p = farm.trading.picks
    qualify_test_strategies(farm); p.save_settings(LIMITS)
    p.set_enabled(True); now = time.time()
    if hist:
        for i in range(60):
            t, close = "OLD%d" % i, now - 100000 + i * 900
            farm.ex("INSERT INTO kalshi_windows(ticker,open_ts,"
                    "close_ts,target,result) VALUES(?,?,?,?,?)",
                    (t, close - 900, close, 100000,
                     "yes" if i < 4 else "no"))
            farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,yes_bid,"
                    "yes_ask,no_bid,no_ask,seconds_left) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (t, close - 600, .09, .10, .89, .91, 600))
        for i in range(13):  # XP shape: 1 win, 12 cheap losses
            farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                    "rule,side,state,price,dollars,pnl,numbers,"
                    "outcome_ts) VALUES(?,'kalshi',?,?,'yes',"
                    "'settled',0.10,10,?,?,?)",
                    (now - 50000 + i * 900, "H%d" % i, MAIN_RULE,
                     5 if i == 0 else -6,
                     json.dumps({"timeframe": "15m"}),
                     now - 49000 + i * 900))
    return tmp, farm, p, now


class AllDataLearning(unittest.TestCase):
    def test_history_changes_the_next_similar_decision(self):
        a, fa, pa, now = make(False)
        b, fb, pb, _ = make(True)
        try:
            self.assertTrue(pa.evaluate([cand()], now))  # passed
            learned = pb._learning(cand(), now)
            self.assertEqual(learned["all_data_extra_edge"], 0.05)  # bounded once
            self.assertLess(learned["learning_factor"], 0.3)
            self.assertEqual(learned["all_data"]["settled_windows"]["n"], 60)
            self.assertEqual(learned["recorded_sources"]["Kalshi windows"], 60)
            out = pb.evaluate([cand()], now)
            self.assertLess(out[0]["dollars"], 10)  # bounded bar, much smaller
        finally:
            a.cleanup(); b.cleanup()

    def test_review_and_live_work_are_visible(self):
        from agent_farm.learning import record_learning_review
        from agent_farm.visual_data import load_live_work
        tmp, farm, p, now = make(True)
        try:
            p.evaluate([cand()], now)
            review = record_learning_review(farm, now, force=True)
            self.assertIn("cheap Kalshi", review["plain"])
            farm.ex("INSERT INTO lane_heartbeat VALUES"
                    "('kalshi-15m',?,?,'ok','checked','{}')",
                    (now, now))
            live = load_live_work(farm, now)
            self.assertTrue(live["now"] and live["choices"])
            text = " ".join(live["learning"])
            self.assertIn("Reviewed", text)
            self.assertIn("settings: bar", text)
            self.assertIn("because", text)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
