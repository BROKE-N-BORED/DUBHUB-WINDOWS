"""Product-shaped audit regressions. Paper only, offline."""
import json, os, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.money import unified_money, start_fake_money, change_fake_amount, executable_sell, kalshi_taker_fee
from agent_farm.visual_data import lane_counts, _windows
from agent_farm import ev, timeutil
from agent_farm.plain import books_table, plain_summary

NOW=1797487200.0
class Case(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.f=Farm(Path(self.tmp.name)/"data");self.addCleanup(self.f.close)
        start_fake_money(self.f,1000,start_watcher=False,now=NOW-86400)
    def pick(self,**kw):
        d=dict(created=NOW-3600,lane="kalshi",symbol="KXBTC15M-X",rule="R",side="yes",group_key="g",state="settled",price=.5,edge=.05,dollars=10.,contracts=20,filled=20,remaining=0,avg_price=.5,fee=0.,numbers="{}",plan="{}",reason="test",pnl=0.,vault=0.,outcome_ts=NOW-60)
        d.update(kw);return self.f.ex("INSERT INTO dynamic_picks(%s) VALUES(%s)"%(",".join(d),",".join("?"*len(d))),tuple(d.values()))

class Money(Case):
    def test_photo_executable_pending_fees(self):
        self.pick(pnl=-.4074,vault=2.569725,fee=1.)
        self.pick(state="open",dollars=87.1849,contracts=105,filled=105,remaining=105,avg_price=.82,fee=1.0849,price=.82)
        self.pick(state="no_fill",fee=4.8096,filled=0,remaining=0)
        self.f.ex("INSERT INTO kalshi_windows(ticker,open_ts,close_ts,target,status,result) VALUES('KXBTC15M-X',?,?,44000,'active','')",(NOW-600,NOW+300))
        self.f.ex("INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,yes_bids_json,no_bids_json) VALUES('KXBTC15M-X',?,1,?,?)",(NOW-10,json.dumps([[.81,4023]]),json.dumps([[.17,100]])))
        m=unified_money(self.f.db,now=NOW)
        self.assertAlmostEqual(m["worth"],996.3265,places=3)
        self.assertAlmostEqual(m["in_trades"],83.9188,places=3)
        self.assertNotIn(4.8096,[round(m["fees"],4)])
        self.assertAlmostEqual(m["cash"]+m["waiting"]+m["in_trades"]+m["vault"],m["worth"],places=4)
    def test_thin_stale_pending_closed(self):
        r=executable_sell([[.9,10],[.5,10]],30,kalshi_taker_fee)
        self.assertEqual((r["sellable"],r["unsellable"]),(20,10));self.assertAlmostEqual(r["value"],13.762,places=3)
        self.pick(state="pending",dollars=87.35,filled=0,remaining=0)
        m=unified_money(self.f.db,now=NOW);self.assertEqual(m["waiting"],87.35);self.assertEqual(m["in_trades"],0)
    def test_amount_deposit_withdrawal_refusal(self):
        self.pick(pnl=17.4077,vault=7.0235)
        self.assertTrue(change_fake_amount(self.f,1100,now=NOW)["ok"])
        m=unified_money(self.f.db,now=NOW);self.assertEqual(m["finished_result"],17.4077);self.assertEqual(m["started"],1100)
        self.pick(state="open",dollars=500,filled=1000,remaining=1000)
        self.assertFalse(change_fake_amount(self.f,1,now=NOW)["ok"])
    def test_external_collision_poly_token(self):
        # Closed campaign 1 must never value Polymarket external 1.
        self.f.ex("INSERT INTO spot_campaigns(id,product,state,start_money,cash,vault,fees,params,lots) VALUES(1,'BTC-USD','CLOSED',50,37.3020,0,0,'{}','[]')")
        self.f.db.executescript("CREATE TABLE IF NOT EXISTS polymarket_signals(id INTEGER PRIMARY KEY,market_id TEXT,token_id TEXT,outcome TEXT,end_ts REAL,fee_rate REAL,fee_exponent REAL);CREATE TABLE IF NOT EXISTS polymarket_orderbooks(id INTEGER PRIMARY KEY,ts REAL,market_id TEXT,token_id TEXT,outcome TEXT,bids_json TEXT,asks_json TEXT,best_bid REAL,best_ask REAL);")
        self.f.ex("INSERT INTO polymarket_signals VALUES(1,'m','no-token','No',?,0.01,1)",(NOW+86400,))
        self.f.ex("INSERT INTO polymarket_orderbooks(ts,market_id,token_id,outcome,bids_json,asks_json,best_bid,best_ask) VALUES(?,'m','no-token','No',?,'[]',.46,.48)",(NOW-10,json.dumps([[.46,1754]])))
        self.f.ex("INSERT INTO polymarket_orderbooks(ts,market_id,token_id,outcome,bids_json,asks_json,best_bid,best_ask) VALUES(?,'m','yes-token','Yes',?,'[]',.99,.995)",(NOW-5,json.dumps([[.99,9999]])))
        self.pick(lane="polymarket",state="open",external_id=1,external_kind="polymarket_signal",dollars=15.11971,filled=32,remaining=32,avg_price=.47,fee=.07971,side="no")
        m=unified_money(self.f.db,now=NOW)
        self.assertLess(m["in_trades"],15);self.assertNotAlmostEqual(m["in_trades"],37.3020,places=2)
        self.assertAlmostEqual(books_table(self.f,now=NOW)[0]["worth_now"],m["worth"],places=2)

class Counts(Case):
    def test_xp_filter_counts(self):
        for i in range(80): self.pick(lane="coins",state="refused",symbol="ETH-USD",filled=0)
        for i in range(10): self.pick(pnl=1.74077,symbol="KXBTC15M-%d"%i)
        c=lane_counts(self.f)
        self.assertEqual(c["coins"]["refused"],80);self.assertEqual(c["coins"]["finished"],0)
        self.assertEqual(c["kalshi"]["finished"],10);self.assertAlmostEqual(c["kalshi"]["finished_result"],17.4077,places=3)
    def test_windows_one_length(self):
        self.f.ex("INSERT INTO kalshi_windows(ticker,open_ts,close_ts,result) VALUES('A15M',0,900,'yes'),('DAY',0,86400,'no'),('B15M',1000,1900,'no')")
        w=_windows(self.f);self.assertEqual(w["shown"],2);self.assertEqual((w["up"],w["down"]),(1,1))

class TimeEv(unittest.TestCase):
    def test_timezones(self):
        old=os.environ.get("TZ")
        try:
            for tz,want in (("America/New_York","1:04 AM EST"),("UTC","6:04 AM UTC")):
                os.environ["TZ"]=tz;time.tzset()
                self.assertIn(want,timeutil.format_time(1797487440,with_date=True,with_zone=True))
        finally:
            if old: os.environ["TZ"]=old
            else: os.environ.pop("TZ",None)
            time.tzset()
    def test_ev_no_floor_history(self):
        p,w=ev.p_used(.8959053,.82,"unproven",0);self.assertEqual(w,.25);self.assertLess(p,.8959)
        self.assertTrue(ev.worth_trading(.01));self.assertFalse(ev.worth_trading(.009))
        self.assertIsNone(ev.historical(9,1,"same")["win_rate"])
        self.assertFalse(hasattr(ev,"DEFAULTS"))

if __name__=="__main__": unittest.main()
