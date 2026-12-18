"""Coin zero-campaign fix: real shapes, whole campaigns, no forcing.

The scan shapes are the VM record of 2026-12-15 (hourly ATR over
1%, spacing under 2%, a few tenths of a percent of clearance,
$50 per trade and $75 on the shared bet), which the old binary
Kelly formula priced at a few dollars and refused every time.
No network: every price below is a saved shape or a counted fake.
"""
import json
import math
import random
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.spot import SpotLanes, campaign_shape, make_campaign

NOW = 1_800_000_000.0
SPOT = {"paper_money": "1000", "campaign_money": "250", "goal_pct": "3",
        "drawdown_pct": "6", "days": "7", "vault_pct": "25",
        "fee_pct": "0.6", "slippage_pct": "0.1", "margin_pct": "0.2",
        "max_spacing_pct": "6", "arb_money": "500"}
DYN = {"allowance": "1000", "per_trade": "50", "exposure": "200",
       "trade_loss_pct": "35", "profit_pct": "40",
       "correlation": "75", "vault_pct": "25"}


def scan(product, price, atr, spacing, volume, spread=0.02,
         state="UPTREND", passed=1, half_life=12.0, prob=0.58, **kw):
    row = {"ts": NOW, "product": product, "state": state,
           "passed": passed, "price": price, "bid": price,
           "ask": price * (1 + spread / 200), "spread_pct": spread,
           "volume_usd": volume, "atr_pct": atr, "spacing_pct": spacing,
           "grid_ok": 1, "score": 0.8, "strategy_evidence": {"qualified": True, "benched": None,
                                  "strategy": "pullback",
                                  "granularity": 3600,
                                  "expected_dollars_per_day": 5.0,
                                  "out_of_sample": {"trades": 12,
                                                    "avg_days_held": 0.5}},
           "reasons": "passes" if passed else state.lower() + ": cash",
           "detail": {"atr": price * atr / 100, "ema20": price,
                      "ema50": price * 0.97, "swing_high": price * 1.03,
                      "candles": 290, "cusum_alarm": False,
                      "probs": {"down": 0.15, "range": prob,
                                "up": 1 - prob - 0.15},
                      "ou": {"phi": 0.95, "half_life_hours": half_life,
                             "z": -0.3}}}
    if state == "UPTREND":
        row["strategy_evidence"] = dict(row["strategy_evidence"],
                                        strategy="pullback")
    row.update(kw)
    return row


# The real latest shapes, rounded: BTC and ETH qualify strongly,
# LTC clears most but is too wild to pair, XRP sits at the hurdle.
REAL = [scan("BTC-USD", 45540.0, 1.266, 1.899, 916_000_000, 0.00002),
        scan("ETH-USD", 1409.0, 1.226, 1.839, 222_000_000, 0.01),
        scan("LTC-USD", 40.0, 1.486, 2.229, 7_900_000, 0.05),
        scan("SOL-USD", 56.0, 1.201, 1.801, 83_000_000, 0.018),
        scan("XRP-USD", 0.75, 0.986, 1.511, 73_000_000, 0.013),
        scan("DOGE-USD", 0.045, 1.197, 1.795, 4_900_000, 0.066,
             state="UNCLEAR", passed=0)]


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.s, self.p = self.farm.spot, self.farm.trading.picks
        self.s.save_settings(SPOT)
        self.s.pick_loss_policy("CUT_LOSSES")
        self.p.save_settings(DYN)
        self.p.set_enabled(True)

    def save(self, rows):
        for r in rows:
            self.farm.ex(
                "INSERT INTO spot_scans(ts,product,state,passed,price,"
                "bid,ask,spread_pct,volume_usd,atr_pct,spacing_pct,"
                "grid_ok,score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,"
                "?,?,?,?,?,?,?)",
                (r["ts"], r["product"], r["state"], r["passed"],
                 r["price"], r["bid"], r["ask"], r["spread_pct"],
                 r["volume_usd"], r["atr_pct"], r["spacing_pct"],
                 r["grid_ok"], r["score"], r["reasons"],
                 json.dumps(r["detail"])))
        return rows


class TestShape(Case):
    def test_minimum_comes_from_lots_and_volatility_not_a_flat_number(self):
        btc = campaign_shape("CYCLE_GRID", 1.266)
        self.assertAlmostEqual(btc["viable_minimum"], 24.81, places=2)
        self.assertLess(campaign_shape("CYCLE_GRID", 0.4)
                        ["viable_minimum"], btc["viable_minimum"])
        self.assertAlmostEqual(
            campaign_shape("TREND_PULLBACK", 1.266)["viable_minimum"],
            10.0)  # one full position, no parked reserve
        # Fewer equal levels when money is tight, four when it is
        # not, and never a lot under the engine's $10 minimum buy.
        for money, lots in ((37.96, 2), (250.0, 4)):
            c = make_campaign("BTC-USD", "CYCLE_GRID",
                              dict({k: float(v) for k, v in SPOT.items()},
                                   campaign_money=money,
                                   loss_policy="CUT_LOSSES"),
                              REAL[0], NOW)
            self.assertEqual(len(c["lots"]), lots)
            self.assertTrue(all(l["money"] >= 10 for l in c["lots"]))
            # Half the deployable money is the initial buy now;
            # the rest is adds below, never parked $0.
            deploy = sum(l["money"] for l in c["lots"])
            self.assertAlmostEqual(c["lots"][0]["money"], deploy / 2)
            self.assertAlmostEqual(c["lots"][0]["level"],
                                   REAL[0]["ask"])

    def test_under_viable_campaign_is_refused_at_the_engine_door(self):
        self.save([REAL[0]])
        out = self.s.start_campaign("BTC-USD", now=NOW, money=5.0)
        self.assertFalse(out["ok"])
        self.assertIn("$10.00", out["reason"])
        self.assertEqual(self.s.campaigns(), [])


class TestRealBatch(Case):
    def test_whole_campaigns_inside_every_cap_and_no_duplicate(self):
        sized = self.p.coin_candidates(self.save(REAL), now=NOW,
                                       start=True)
        campaigns = self.s.campaigns()
        self.assertTrue(campaigns)
        self.assertTrue(all(c["strategy"]=="TREND_PULLBACK" and len(c["lots"])==1 and c["lots"][0]["qty"]>0 and abs(c["cash"])<1e-9 for c in campaigns))
        # Only deployable money counts against the shared cap.
        self.assertLessEqual(self.p.summary(NOW)["cap_working"], 1000.01)
        for c in campaigns:
            self.assertGreater(c["start_money"], 0)
            self.assertTrue(all(l["money"] >= 10 for l in c["lots"]))
            self.assertEqual(c["state"], "ACTIVE")
        by = {r["symbol"]: r for r in self.p.picks()}
        self.assertEqual(by["DOGE-USD"]["state"], "refused")  # unclear
        self.assertTrue(all(r["expected"] == 0
                            for r in sized))  # no invented profit
        # Its own plan and the full role crew, on the record.
        plan = json.loads(by["BTC-USD"]["plan"])
        # An hourly signal gets 16 hours, not the typed 7 days:
        # goal and stop come from its own ATR move and the full
        # cost stack, with the typed 3%/6% only as ceilings.
        horizon = plan["horizon_plan"]
        self.assertEqual(horizon["horizon_seconds"], 16 * 3600)
        self.assertEqual(plan["campaign_days"], horizon["days"])
        self.assertEqual(plan["profit_pct"], round(horizon["goal_pct"], 2))
        self.assertEqual(plan["stop_loss_pct"], round(horizon["drawdown_pct"], 2))
        self.assertGreater(plan["profit_pct"], 0.0)
        self.assertAlmostEqual(horizon["goal_pct"] + horizon["cost_pct"],
                               horizon["setup_move_pct"], places=5)
        roles = [r["role"] for r in
                 self.p.role_records(by["BTC-USD"]["id"])]
        for role in ("Coordinator", "Scanner", "Sizing/Allocator",
                     "Exit Manager", "Paper Execution"):
            self.assertIn(role, roles)
        sizing = next(r for r in self.p.role_records(by["BTC-USD"]["id"])
                      if r["role"] == "Sizing/Allocator")
        self.assertIn("No expected profit is claimed", sizing["reason"])
        self.assertNotIn("Kelly", sizing["reason"])
        # Judging the same scan again opens nothing twice.
        self.p.coin_candidates(REAL, now=NOW + 60, start=True)
        self.assertEqual(len(self.s.campaigns()), len(campaigns))

    def test_approved_coin_buys_now_and_planned_sell_is_automatic(self):
        sized = self.p.coin_candidates(self.save([REAL[0]]), now=NOW,
                                       start=True)
        self.assertGreater(sized[0]["dollars"], 0)
        c = self.s.campaigns()[0]
        bought = sum(l["cost"] for l in c["lots"])
        self.assertGreater(bought, 10.0)       # meaningful, same cycle
        self.assertGreater(c["lots"][0]["qty"], 0)
        self.assertGreater(c["fees"], 0)
        self.assertAlmostEqual(c["cash"] + bought, c["start_money"],
                               places=6)
        fills = self.farm.q("SELECT * FROM spot_fills")
        self.assertEqual([f["side"] for f in fills], ["buy"])
        self.assertIn("Coinbase ask", fills[0]["reason"])
        # Planned profit/trailing sell by itself, no approval.
        self.s.get = lambda _url: {"bid": "49000", "ask": "49010",
                                   "price": "49000", "volume": "1000"}
        self.s.update_paper(NOW + 60)
        self.assertIn("sell", [f["side"] for f in
                               self.farm.q("SELECT * FROM spot_fills")])

    def test_zero_approved_campaign_released_then_rejudged_once(self):
        self.p.coin_candidates(self.save([REAL[0]]), now=NOW, start=True)
        old = self.s.campaigns()[0]
        # Recreate the 2026-12-16 defect: approved, $0 bought.
        self.farm.ex("DELETE FROM spot_fills WHERE campaign_id=?",
                     (old["id"],))
        for lot in old["lots"]:
            lot.update(qty=0.0, cost=0.0)
        old.update(cash=old["start_money"], fees=0.0)
        self.s._store(old)
        self.p.coin_candidates([REAL[0]], now=NOW + 60, start=True)
        picks = self.farm.q("SELECT * FROM dynamic_picks WHERE "
                            "lane='coins' ORDER BY id")
        self.assertEqual(picks[0]["state"], "refused")
        self.assertIn("released first", picks[0]["reason"])
        live = [c for c in self.s.campaigns() if c["state"] != "CLOSED"]
        self.assertEqual(len(live), 1)
        self.assertGreater(sum(l["cost"] for l in live[0]["lots"]), 0)
        self.assertAlmostEqual(self.p.summary(NOW + 60)["committed"],
                               picks[-1]["dollars"], places=4)

    def test_range_grid_refused_and_filled_grid_converted(self):
        row=dict(REAL[0], state="RANGE")
        self.p.coin_candidates(self.save([row]), now=NOW, start=True)
        self.assertEqual(self.s.campaigns(), [])
        self.assertIn("proven-negative dip grid", self.p.picks()[0]["reason"])
        # Real filled legacy grid: fill kept, lots/reserve released.
        self.p.coin_candidates(self.save([REAL[1]]), now=NOW, start=True)
        c=self.s.campaigns()[0]; cost=c["lots"][0]["cost"]/2
        c["strategy"]="CYCLE_GRID"; c["lots"][0].update(cost=cost, qty=c["lots"][0]["qty"]/2, money=cost)
        c["lots"].append({"level":1,"money":20,"qty":0,"cost":0,"sold_ts":None,"sold_price":None})
        c["cash"]=c["start_money"]-cost; self.s._store(c)
        out=self.s.convert_grid_positions(NOW+60); c=self.s.campaigns()[0]
        self.assertEqual((c["strategy"],len(c["lots"]),c["cash"]),("SINGLE_POSITION",1,0))
        self.assertAlmostEqual(c["start_money"],cost); self.assertGreater(out[0]["released"],0)
        self.assertAlmostEqual(self.p.summary(NOW+60)["cash"]+self.p.summary(NOW+60)["committed"],1000,places=2)

    def test_bad_edge_downtrend_and_thin_volume_stay_cash(self):
        rows = [scan("BTC-USD", 100.0, 0.2, 1.2, 90_000_000),
                scan("ETH-USD", 100.0, 1.2, 1.8, 90_000_000,
                     state="DOWNTREND", passed=0),
                scan("SOL-USD", 100.0, 1.2, 1.8, 5_000)]
        self.p.coin_candidates(self.save(rows), now=NOW, start=True)
        self.assertEqual(self.s.campaigns(), [])
        self.assertTrue(all(r["state"] == "refused"
                            for r in self.p.picks()))

    def test_typed_campaign_money_bounds_a_lone_coin(self):
        self.p.save_settings({"per_trade": "500", "exposure": "1000",
                              "correlation": "1000"})
        sized = self.p.coin_candidates(self.save([REAL[0]]), now=NOW,
                                       start=True)
        self.assertLessEqual(sized[0]["dollars"], 1000)
        self.assertGreaterEqual(sized[0]["dollars"],
                                sized[0]["viable_minimum"])
        self.assertEqual(len(self.s.campaigns()[0]["lots"]), 1)

    def test_trend_coin_uses_its_measured_move_not_grid_spacing(self):
        row = scan("BTC-USD", 100.0, 1.2, 1.511, 90_000_000,
                   state="UPTREND", prob=0.25)
        row["detail"]["probs"] = {"down": 0.1, "range": 0.25, "up": 0.65}
        # The pullback is actually met at the ask; an unmet one is
        # refused, never parked as a $0 approved position.
        row["detail"].update(ema20=100.0, swing_high=102.0)
        sized = self.p.coin_candidates(self.save([row]), now=NOW,
                                       start=True)
        self.assertGreater(sized[0]["dollars"], 0)
        self.assertEqual(self.s.campaigns()[0]["strategy"],
                         "TREND_PULLBACK")
        self.assertEqual(len(self.s.campaigns()[0]["lots"]), 1)

    def test_full_paper_cycle_buy_monitor_sell_grade_learn(self):
        self.p.coin_candidates(self.save([REAL[0]]), now=NOW, start=True)
        self.farm.trading.set_exit_permission("lane", "coins",
                                              "Ask me first")
        price = [45000.0]
        self.s.get = lambda _url: {"bid": str(price[0]),
                                   "ask": str(price[0] + 10),
                                   "price": str(price[0]),
                                   "volume": "1000"}
        self.s.update_paper(NOW + 60)          # position monitored
        self.assertGreater(sum(l["qty"] for l in
                               self.s.campaigns()[0]["lots"]), 0)
        price[0] = 38000.0                     # through the drawdown
        notes = self.s.update_paper(NOW + 120)
        saved = self.s.campaigns()[0]
        self.assertEqual(saved["state"], "CLOSED")
        self.assertEqual(sum(l["qty"] for l in saved["lots"]), 0)
        sides = [r["side"] for r in self.farm.q(
            "SELECT side FROM spot_fills ORDER BY id")]
        self.assertIn("buy", sides); self.assertIn("sell", sides)
        self.assertEqual(self.farm.q(
            "SELECT * FROM approvals WHERE kind='trade_exit'"), [])
        self.p.sync_coin_picks(NOW + 120)
        pick = self.farm.one("SELECT * FROM dynamic_picks "
                             "WHERE lane='coins' ORDER BY id DESC")
        self.assertEqual(pick["state"], "settled")
        roles = {r["role"] for r in self.farm.q(
            "SELECT role FROM dynamic_roles WHERE pick_id=?",
            (pick["id"],))}
        self.assertTrue({"Exit Manager", "Grader",
                         "Memory/Dreaming"} <= roles)

    def test_coin_learning_bar_is_in_coin_units(self):
        for i in range(3):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
                "state,dollars,pnl,numbers,outcome_ts) VALUES(?,?,?,?,?,"
                "'settled',40,-1,?,?)",
                (NOW - 9000 + i, "coins", "BTC-USD", "Coin scanner",
                 "long", json.dumps({"timeframe": "1h"}), NOW - 8000))
        learned = self.p._learning(
            {"lane": "coins", "rule": "Coin scanner", "side": "long",
             "timeframe": "1h"}, NOW)
        # A tenth of a percent more clearance, not the binary
        # lane's two percent, which no coin could ever clear.
        self.assertTrue(0 < learned["learning_extra_edge"] <= 0.0025)
        self.assertLess(learned["learning_factor"], 1.0)

    def test_cooldown_yields_to_a_changed_spread(self):
        a, b = dict(REAL[4]), dict(REAL[4], spread_pct=0.001)
        self.assertEqual(SpotLanes._cooldown_key(a),
                         SpotLanes._cooldown_key(dict(a)))
        self.assertNotEqual(SpotLanes._cooldown_key(a),
                            SpotLanes._cooldown_key(b))


class TestContinuous(Case):
    def test_continuous_poll_starts_campaigns_by_itself(self):
        r, x, source = random.Random(0), 0.0, []
        for _i in range(320):
            x += 0.002 + r.gauss(0, 0.0035)  # real uptrend
            source.append(100 * math.exp(x))
        calls = []

        def getter(url):
            calls.append(url)
            if url.endswith("/ticker"):
                return {"bid": "179.99", "ask": "180.01", "price": "180",
                        "volume": "1000000"}
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            g = int(q["granularity"][0])
            start = datetime.strptime(
                q["start"][0], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).timestamp()
            end = datetime.strptime(
                q["end"][0], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).timestamp()
            n = int((end - start) // g)
            scale = {60: 0.05, 300: 0.15, 900: 0.35, 3600: 1.0}[g]
            return [[start + i * g,
                     (100 + (c - 100) * scale) * (1 - 0.0075 * scale),
                     (100 + (c - 100) * scale) * (1 + 0.0075 * scale),
                     100 + (c - 100) * scale,
                     100 + (c - 100) * scale, 1000]
                    for i, c in enumerate(source[-n:])]

        self.s.get = getter
        self.farm.set_setting("spot_continuous", "1")
        result = self.s.continuous_poll(NOW)
        self.assertTrue(result["scanned"], result["reason"])
        campaigns = self.s.campaigns()
        # Joshua 2026-12-16: walk-forward that does not clear the
        # proof bar sizes paper down, it does not ban it. Coins
        # whose scanner, cost, spread and volume gates pass run
        # real paper campaigns; nothing is forced past a gate.
        self.assertTrue(campaigns)
        self.assertTrue(self.p.picks())
        self.assertTrue(any(r["state"] == "open"
                            for r in self.p.picks()))
        # The next due scan does not double a working coin.
        self.s.continuous_poll(NOW + 300)
        products = [c["product"] for c in self.s.campaigns()
                    if c["state"] != "CLOSED"]
        self.assertEqual(len(products), len(set(products)))


if __name__ == "__main__":
    unittest.main()
