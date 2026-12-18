"""The 2026-12-15 pacing fix, offline and counted.

v1.8 had spacing but no budget: main 2 + priority quotes/books/
settled + 5-minute + longer page/books + settled + history could
stack into one minute, a 5xx retry was uncounted, a new process
forgot the spacing, and one success reset the 429 streak, so the
pause kept coming back at five minutes. Fake HTTP only here.
"""
import sys, tempfile, types, unittest, urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.records import RecordsKeeper
from agent_farm.trading import (KALSHI_BASE, PublicDataError,
                                RateLimitedGetter)
from test_v18_kalshi import Case, NOW, market

def getter(path, wall, calls, fail=None):
    def http(url):
        calls.append(url)
        if fail and fail[0]:
            raise urllib.error.HTTPError(url, fail[0], "x", {}, None)
        return {"ok": len(calls)}
    return RateLimitedGetter(http, sleeper=lambda n: wall.__setitem__(0, wall[0]+n),
                             wall_clock=lambda: wall[0], jitter=lambda: 0,
                             state_path=path)

class Budget(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.wall=[1_800_000_000.0]
        self.calls=[]; self.path=Path(self.tmp.name)/"state.json"
    def tearDown(self): self.tmp.cleanup()
    def test_cross_process_reserve_cache_and_no_retry(self):
        a=getter(self.path,self.wall,self.calls)
        b=getter(self.path,self.wall,self.calls)  # another process, same data
        # Surplus (background) cap is 2/45s with zero reserve: it
        # can spend only what the 7 reserved starts leave of 9.
        for i in range(2):
            with a.kalshi_lane("background"): a(KALSHI_BASE+"/m?i=%d"%i)
        with self.assertRaises(PublicDataError) as e:
            with b.kalshi_lane("background"): b(KALSHI_BASE+"/m?i=9")
        self.assertTrue(e.exception.budget); self.assertEqual(len(self.calls),2)
        with b.kalshi_lane("essential"):
            b(KALSHI_BASE+"/m?i=3"); b(KALSHI_BASE+"/m?i=4")
            # Main got its whole 2 reserve, but a third start would
            # eat priority/fast/longer room, so the reserve rule
            # refuses it even under main's own cap of 3.
            with self.assertRaises(PublicDataError): b(KALSHI_BASE+"/m?i=5")
        self.assertEqual(len(self.calls),4)
        b(KALSHI_BASE+"/m?i=4"); self.assertEqual(len(self.calls),4)  # cache
        # Every other lane still gets its reserve, cross-process,
        # and together they land exactly on the 9/45s total.
        n=10
        for lane,count in (("priority",2),("fast",2),("longer",1)):
            for _ in range(count):
                n+=1
                with b.kalshi_lane(lane): b(KALSHI_BASE+"/m?i=%d"%n)
        self.assertEqual(len(self.calls),9)  # hard 45s cap, both processes
        with self.assertRaises(PublicDataError):
            with a.kalshi_lane("longer"): a(KALSHI_BASE+"/m?i=99")
        self.wall[0]+=61; fail=[500]; c=getter(self.path,self.wall,self.calls,fail)
        with self.assertRaises(urllib.error.HTTPError): c(KALSHI_BASE+"/m?x=1")
        self.assertEqual(len(self.calls),10)  # no inline Kalshi retry
    def test_success_then_429_escalates_and_pause_is_silent(self):
        fail=[429]; g=getter(self.path,self.wall,self.calls,fail)
        with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/m?a=1")
        first=g.kalshi_paused_until-self.wall[0]; self.assertEqual(first,300)
        for _ in range(20):
            with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/m?a=2")
        self.assertEqual(len(self.calls),1)  # no auto-retry loop
        self.wall[0]=g.kalshi_paused_until+1; fail[0]=None
        g(KALSHI_BASE+"/m?a=3")              # the success that used to reset it
        fail[0]=429
        with self.assertRaises(PublicDataError): g(KALSHI_BASE+"/m?a=4")
        self.assertEqual(g.kalshi_429_streak,2)
        self.assertEqual(g.kalshi_paused_until-self.wall[0],900)

    def test_priority_bursts_never_starve_later_main_checks(self):
        g=getter(self.path,self.wall,self.calls); base=self.wall[0]; n=0
        for minute in range(10):
            self.wall[0]=base+minute*60
            for _ in range(2):       # main open + book, every minute
                n+=1
                with g.kalshi_lane("essential"): g(KALSHI_BASE+"/m?n=%d"%n)
            for _ in range(10):      # priority wants far more than exists
                n+=1
                try:
                    with g.kalshi_lane("priority"): g(KALSHI_BASE+"/m?n=%d"%n)
                except PublicDataError as e:
                    self.assertTrue(e.budget); break
        # Main's 2 a minute all landed (none raised above), and
        # priority stopped at its own 24/10m cap: 20 + 24, well
        # inside the 74/10m total, broad reserves never eaten.
        self.assertLessEqual(len(self.calls),44)
        self.assertGreaterEqual(len(self.calls),20)

class WorstPoll(Case):
    def test_every_lane_due_stays_inside_minute_budget(self):
        network=[]; wall=self.wall
        def sleep(n): wall[0]+=n; self.clock[0]+=n
        g=RateLimitedGetter(lambda u:(network.append(u),{"ok":1})[1],
            sleeper=sleep, wall_clock=lambda:wall[0], jitter=lambda:0,
            state_path=Path(self.farm.data_dir)/"kalshi-rate-state.json")
        self.client.getter=g; original=self.client._call; n=[0]
        def counted(call):
            n[0]+=1; g(KALSHI_BASE+"/probe?n=%d"%n[0]); original(call)
        self.client._call=counted
        self.farm.set_setting("trading_recording","1")
        for i in range(10):
            t="KXBTCD-O%d"%i; self.open_pick(t)
            self.client.open_rows.setdefault("KXBTCD",[]).append(
                market(t,NOW+7200-86400,NOW+7200))
        self.client.open_rows["KXBTC5M"]=[market("KXBTC5M-CUR",NOW-120,NOW+180)]
        self.t.upsert_window({"ticker":"KXBTC15M-OLD","event_ticker":"x",
            "open_ts":NOW-1800,"close_ts":NOW-900,"target":65000.0,
            "status":"active","result":"","source":"recorded"})
        self.t.recording_poll(now=NOW)
        try:
            self.t.history_due_slice(now=NOW)
        except Exception:
            pass
        self.assertLessEqual(len(network),9)  # the 9/45s total
        self.assertEqual(self.client.calls[0],("main-open",))  # main first
        self.assertIn("book",[c[0] for c in self.client.calls])

class Decoupled(Case):
    def coins(self):
        seen=[]
        self.farm.spot=types.SimpleNamespace(continuous_poll=lambda now,**kw:
            (seen.append(now),{"ran":True,"rows":[{"symbol":"BTC"}],
                               "detail":"Coin prices checked."})[1])
        return seen
    def test_kalshi_429_and_off_still_run_coins_and_records(self):
        seen=self.coins(); self.farm.set_setting("trading_recording","1")
        self.farm.set_setting("trading_kalshi_paused_until",repr(NOW+900))
        r=self.t.recording_poll(now=NOW)
        self.assertEqual(self.client.calls,[]); self.assertEqual(seen,[NOW])
        self.assertTrue(r.coins["rows"])
        out=RecordsKeeper(self.farm).background_pass(now=NOW,seconds=30)
        self.assertIsInstance(out,dict); self.assertNotIn("error",out)
        self.farm.set_setting("trading_recording","0")
        self.t.recording_poll(now=NOW+60)
        self.assertEqual(seen,[NOW,NOW+60]); self.assertEqual(self.client.calls,[])

if __name__=="__main__": unittest.main()
