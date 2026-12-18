"""Kalshi 429 pacing: request counts, pause, no retry storm."""
import sys, unittest, urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent)); sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.trading import (KALSHI_BASE, PublicDataError, PublicMarkets,
                                RateLimitedGetter, TradingHive)
from test_trading import TradingCase, market

class Counting:
    def __init__(self, inner): self.inner=inner; self.calls=[]
    def open_market(self, now=None): self.calls.append("open"); return self.inner.open_market(now)
    def orderbook(self, ticker, depth=50): self.calls.append("book"); return self.inner.orderbook(ticker,depth)
    def markets(self, status, limit=100, cursor=""): self.calls.append(status); return self.inner.markets(status,limit,cursor)

class TestGetter(unittest.TestCase):
    def getter(self, fn, wall):
        return RateLimitedGetter(getter=fn, sleeper=lambda n: None,
            clock=lambda: 0.0, wall_clock=lambda: wall[0], jitter=lambda: 30)
    def test_429_no_retry_then_no_network_while_paused(self):
        wall=[1000.0]; calls=[]
        def fn(url):
            calls.append(url); raise urllib.error.HTTPError(url,429,"no",{},None)
        g=self.getter(fn,wall)
        with self.assertRaises(PublicDataError) as c: g(KALSHI_BASE+"/markets")
        self.assertTrue(c.exception.rate_limited); self.assertEqual(len(calls),1)
        self.assertEqual(g.kalshi_paused_until,1000+300+30)  # 5 min + jitter
        with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/markets")
        self.assertEqual(len(calls),1)  # paused call never reached network
    def test_reset_header_and_escalation(self):
        wall=[1000.0]
        def fn(url): raise urllib.error.HTTPError(url,429,"no",{"X-RateLimit-Reset":"800"},None)
        g=self.getter(fn,wall)
        with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/markets")
        self.assertEqual(g.kalshi_paused_until,1000+800+30)
        wall[0]=g.kalshi_paused_until+1
        with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/markets")
        self.assertEqual(g.kalshi_429_streak,2)
        self.assertGreaterEqual(g.kalshi_paused_until-wall[0],900)
    def test_kalshi_spacing_five_seconds(self):
        state={"now":0.0}; starts=[]
        g=RateLimitedGetter(getter=lambda u: starts.append(state["now"]) or {},
            sleeper=lambda n: state.__setitem__("now",state["now"]+n),
            clock=lambda: state["now"], wall_clock=lambda: 1000)
        g(KALSHI_BASE+"/a"); g(KALSHI_BASE+"/b")
        self.assertEqual(starts,[0.0,5.0])

class TestPollCounts(TradingCase):
    def setUp(self):
        super().setUp(); self.count=Counting(self.client); self.t.client=self.count
    def test_normal_poll_two_kalshi_and_duplicate_zero(self):
        self.t.poll_once(now=self.now)
        self.assertEqual(self.count.calls,["open","book"])
        r=self.t.poll_once(now=self.now+10)
        self.assertIn("duplicate",r.skipped); self.assertEqual(len(self.count.calls),2)
    def test_settled_only_when_closed_unsettled_and_recheck_gap(self):
        self.t.upsert_window({"ticker":"OLD-CLOSED","event_ticker":"x","open_ts":self.now-1800,
            "close_ts":self.now-900,"target":1,"status":"closed","result":"",
            "expiration_value":None,"settlement_ts":None,"volume":1,"source":"recorded"})
        self.t.poll_once(now=self.now); self.assertEqual(self.count.calls,["open","book","settled"])
        # Fake settled rows do not resolve OLD-CLOSED; still no recheck at +60.
        self.t.poll_once(now=self.now+60); self.assertEqual(self.count.calls[-2:],["open","book"])
        self.t.poll_once(now=self.now+180); self.assertEqual(self.count.calls[-2:],["open","book"])
        self.t.poll_once(now=self.now+360); self.assertEqual(self.count.calls[-1],"settled")
    def test_429_open_stops_rest_of_poll(self):
        def boom(now=None):
            self.count.calls.append("open"); raise PublicDataError("paused (429)",rate_limited=True)
        self.count.open_market=boom
        r=self.t.poll_once(now=self.now)
        self.assertEqual(self.count.calls,["open"]); self.assertIn("429"," ".join(r.errors))
    def test_book_429_keeps_pending_and_data(self):
        self.numbers(); self.t.poll_once(now=self.now); self.t.enter_paper("yes",now=self.now)
        def boom(ticker,depth=50):
            self.count.calls.append("book"); raise PublicDataError("paused (429)",rate_limited=True)
        self.count.orderbook=boom
        self.t.poll_once(now=self.now+60)
        self.assertEqual(self.t.paper_orders()[0]["state"],"pending")
        self.assertEqual(len(self.t.snapshots(ticker="KXBTC15M-LIVE")),2)
    def test_persisted_pause_survives_restart_no_calls(self):
        self.farm.set_setting("trading_kalshi_paused_until",repr(self.now+900))
        self.farm.set_setting("trading_kalshi_429_streak","2")
        calls=[]
        g=RateLimitedGetter(getter=lambda u: calls.append(u) or {},wall_clock=lambda:self.now)
        t=TradingHive(self.farm,PublicMarkets(g),lambda u: calls.append(u) or {})
        r=t.poll_once(now=self.now)
        self.assertTrue(t.rate_limit_state(self.now)["paused"])
        self.assertIn("paused until",r.skipped); self.assertEqual(calls,[])

class TestAutoResume(TradingCase):
    def setUp(self):
        super().setUp(); self.count=Counting(self.client); self.t.client=self.count
        self.farm.set_setting("trading_recording","1")
    def test_explicit_off_stays_off_zero_network(self):
        self.farm.set_setting("trading_recording","0")
        r=self.t.recording_poll(now=self.now)
        self.assertIn("you turned it off",r.skipped); self.assertEqual(self.count.calls,[])
    def test_pause_zero_network_then_expired_resumes_itself(self):
        self.farm.set_setting("trading_kalshi_paused_until",repr(self.now+900))
        r=self.t.recording_poll(now=self.now)
        self.assertIn("resumes by",r.skipped); self.assertEqual(self.count.calls,[])
        self.assertEqual(self.farm.get_setting("trading_recording"),"1")
        self.client.live=market("KXBTC15M-LIVE",self.now+1800)
        r=self.t.recording_poll(now=self.now+901)
        self.assertEqual(self.count.calls,["open","book"]); self.assertTrue(r.snapshot)
    def test_restart_during_pause_then_expiry_resumes(self):
        self.farm.set_setting("trading_kalshi_paused_until",repr(self.now+900))
        self.farm.set_setting("trading_kalshi_429_streak","2")
        t=TradingHive(self.farm,self.count,self.t.feed_getter)  # process restart
        self.assertEqual(t.recording_poll(now=self.now).snapshot,None)
        self.assertEqual(self.count.calls,[])
        self.client.live=market("KXBTC15M-LIVE",self.now+1800)
        self.assertTrue(t.recording_poll(now=self.now+901).snapshot)
        self.assertEqual(self.count.calls,["open","book"])
    def test_repeated_429_escalates_never_permanent_off(self):
        wall=[1000.0]; fail=[True]
        def fn(url):
            if fail[0]: raise urllib.error.HTTPError(url,429,"no",{},None)
            return {"ok":True}
        g=RateLimitedGetter(getter=fn,sleeper=lambda n:None,clock=lambda:0.0,
                            wall_clock=lambda:wall[0],jitter=lambda:30)
        for base in (300,900,1800):
            with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/markets")
            self.assertEqual(g.kalshi_paused_until,wall[0]+base+30)
            wall[0]=g.kalshi_paused_until+1  # expiry always lets it try again
        fail[0]=False
        self.assertEqual(g(KALSHI_BASE+"/markets"),{"ok":True})
        self.assertEqual(g.kalshi_429_streak,3)  # one success never resets it
        wall[0] += 7201
        self.assertEqual(g(KALSHI_BASE+"/markets?later=1"),{"ok":True})
        self.assertEqual((g.kalshi_429_streak,g.kalshi_paused_until),(0,0.0))
        self.assertEqual(self.farm.get_setting("trading_recording"),"1")

if __name__=="__main__": unittest.main()
