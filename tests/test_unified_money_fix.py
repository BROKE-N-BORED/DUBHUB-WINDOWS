"""2026-12-16 money fix: one allowance, meaningful sizing, learning
that changes trades, home_state that adds up. Offline, paper only.
No claim of an edge: fixtures prove accounting and refusal, not
profit."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import kalshi_pairs
from agent_farm.core import Farm
from agent_farm.home_state import get_home_state
from agent_farm.money import (meaningful_minimum, migrate_unified_money,
                              start_fake_money, unified_money)
from agent_farm.picks import allocate
from agent_farm.trading import (KALSHI_LANE_BUDGETS, KALSHI_LANE_RESERVES,
                                PollResult)

NOW = 1_800_000_000.0
LIMITS = {"allowance": 1000, "per_trade": 250, "exposure": 800,
          "correlation": 500, "trade_loss_pct": 35, "profit_pct": 40,
          "vault_pct": 25}


def cand(**kw):
    d = dict(lane="kalshi", symbol="W", rule="R", side="yes",
             group_key="g", price=.5, calibrated_prob=.58, edge=.08,
             uncertainty=.04, evidence_n=0, liquidity=10000,
             spread=.01, timeframe="15m", timeframe_seconds=900,
             seconds_left=600, proof_size_factor=.75)
    d.update(kw)
    return d


class Sizing(unittest.TestCase):
    def test_no_hidden_choke_no_token_no_forcing(self):
        # Market-anchored paper-test sizing: the model does not get
        # face value, no arbitrary floor inflates a small honest
        # size, and a deal that dies after fees stays $0.
        typical = allocate([cand()], LIMITS)[0]
        self.assertEqual(typical["sizing"]["p_used"], 0.52)
        # Phase 2 sizing governor (floor fraction 0.10 for an
        # unproven lane): this candidate's edge over its
        # fee-loaded cost is a quarter of a point, so its honest
        # size lands under the meaningful minimum and it gets $0.
        # That is the governor's stated floor, not a hidden choke:
        # the same shape at a clearer edge sizes at once, below.
        self.assertEqual(typical["dollars"], 0)
        sized = allocate([cand(calibrated_prob=.60)], LIMITS)[0]
        self.assertGreater(sized["dollars"], 0)
        strong = allocate([cand(calibrated_prob=.65, price=.4)],
                          LIMITS)[0]
        self.assertLess(sized["dollars"], strong["dollars"])
        self.assertEqual(allocate([cand(calibrated_prob=.55)],
                                  LIMITS)[0]["dollars"], 0)
        thin = allocate([cand(calibrated_prob=.65, price=.4,
                              liquidity=10)], LIMITS)[0]
        self.assertTrue(0 < thin["dollars"] <= 10)
        # The depth-cap note itself is proven in
        # test_dynamic_picks; here the thin book still bounds it.
        self.assertEqual(allocate([cand(calibrated_prob=.5)],
                                  LIMITS)[0]["dollars"], 0)
        crowded = allocate([cand(symbol=str(i)) for i in range(20)],
                           LIMITS, cash=200)
        funded = [r["dollars"] for r in crowded if r["dollars"]]
        self.assertLessEqual(sum(funded), 200)
        self.assertTrue(all(d > 0 for d in funded), funded)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)

    def pick(self, lane="kalshi", state="settled", dollars=50.0,
             pnl=0.0, vault=0.0, symbol="KXBTC15M-T1-15", **kw):
        cols = dict(created=NOW - 3600, lane=lane, symbol=symbol,
                    rule="R", side="yes", group_key="g-" + lane,
                    state=state, price=.5, edge=.05, dollars=dollars,
                    contracts=100, filled=100, remaining=100,
                    avg_price=.5, fee=1.0, numbers="{}", plan="{}",
                    reason="test", pnl=pnl, vault=vault,
                    outcome_ts=NOW - 60)
        cols.update(kw)
        return self.farm.ex(
            "INSERT INTO dynamic_picks(%s) VALUES(%s)"
            % (",".join(cols), ",".join("?" * len(cols))),
            tuple(cols.values()))


class OneAllowance(Case):
    def test_migration_preserves_records_retires_cash(self):
        f = self.farm
        for k, v in (("dyn_allowance", "1000"), ("dyn_dynamic_bounds", "1"),
                     ("spot_paper_money", "1000"), ("spot_arb_money", "500"),
                     ("spot_campaign_money", "250"),
                     ("trading_paper_money", "100")):
            f.set_setting(k, v)
        self.pick(pnl=20.0, vault=5.0)
        self.pick(state="open", dollars=100.0, contracts=200, filled=200, remaining=200, fee=0.0)
        f.ex("INSERT INTO kalshi_paper(ticker,side,contracts,"
             "entry_price,state,pnl,vault,entry_ts) VALUES('OLD',"
             "'yes',10,.5,'settled',50,25,?)", (NOW,))
        out = migrate_unified_money(f.db, now=NOW)
        self.assertEqual(out["records_preserved"]["dynamic_picks"], 2)
        self.assertEqual(out["records_preserved"]["kalshi_paper"], 1)
        for k in ("spot_paper_money", "spot_arb_money",
                  "spot_campaign_money", "trading_paper_money"):
            self.assertEqual(f.get_setting(k, ""), "")
        m = unified_money(f.db, now=NOW)
        # $1,000 once: +$20 finished (manual +$50 excluded), $5 vault
        # inside worth, $100 open at cost (no saved bid).
        self.assertEqual((m["started"], m["finished_result"], m["vault"]),
                         (1000.0, 20.0, 5.0))
        self.assertAlmostEqual(m["cash"] + m["working"] + m["vault"],
                               m["worth"], places=6)
        self.assertAlmostEqual(m["worth"], 1020.0)
        self.assertEqual(migrate_unified_money(f.db, now=NOW + 9),
                         out)  # idempotent

    def test_cash_cannot_double_spend_across_lanes(self):
        f = self.farm
        start_fake_money(f, 1000, start_watcher=False, now=NOW)
        self.pick(state="open", dollars=300.0, contracts=600, filled=600, remaining=600, fee=0.0)
        f.ex("INSERT INTO arb_trades(ts,product,direction,state,"
             "quantity,buy_cost,net) VALUES(?, 'T','Kalshi Yes+No',"
             "'OPEN',100,200,0)", (NOW,))
        m = unified_money(f.db, now=NOW)
        self.assertEqual((m["committed"], m["cash"]), (500.0, 500.0))
        self.assertEqual(f.spot.balance()["available"], 500.0)
        self.assertEqual(f.spot.arbitrage_balance()["cash_room"], 500.0)  # actual cash, no exposure cap
        from agent_farm.risk import portfolio_snapshot
        snap = portfolio_snapshot(f)
        self.assertEqual((snap["reserved_dollars"], snap["cash_dollars"]),
                         (500.0, 500.0))
        self.assertEqual(f.trading.picks.summary(NOW)["cash"], 500.0)

    def test_one_click_start_nothing_preselected(self):
        f = self.farm
        self.assertIsNone(unified_money(f.db))
        out = start_fake_money(f, 1000, start_watcher=False, now=NOW)
        self.assertTrue(out["ok"])
        self.assertEqual(f.get_setting("spot_paper_money", ""), "")
        self.assertEqual(f.get_setting("spot_arb_money", ""), "")
        self.assertEqual(f.get_setting("dyn_enabled"), "1")
        self.assertEqual(f.get_setting("trading_recording"), "1")
        self.assertEqual(f.get_setting("spot_continuous"), "1")
        self.assertFalse(start_fake_money(f, 500, start_watcher=False)["ok"])

    def test_two_leg_from_same_cash_and_settles(self):
        f = self.farm
        start_fake_money(f, 1000, start_watcher=False, now=NOW)
        book = {"ticker": "T1", "id": 7, "receipt_ts": NOW,
                "yes": [[.60, 500]], "no": [[.50, 500]]}  # asks .50/.40
        r = PollResult(ts=NOW); r.orderbook = book
        scan = f.trading._kalshi_yes_no_scans(r, NOW)[0]
        self.assertIsNotNone(scan["trade"], scan["reason"])
        m = unified_money(f.db, now=NOW)
        self.assertGreater(m["committed"], 20)
        self.assertLessEqual(m["committed"], 1000)  # real depth + actual cash
        self.assertAlmostEqual(m["cash"], 1000 - m["committed"], places=6)
        f.ex("INSERT INTO kalshi_windows(ticker,result) VALUES('T1','yes')")
        kalshi_pairs.settle(f.trading, NOW + 900)
        m = unified_money(f.db, now=NOW + 900)
        self.assertEqual(m["committed"], 0.0)
        self.assertGreater(m["finished_result"], 0)
        self.assertAlmostEqual(m["cash"] + m["working"] + m["vault"],
                               m["worth"], places=6)


class Learning(Case):
    def test_defaults_change_size_and_dreaming_no_change(self):
        from agent_farm.learning import adjustment_for, learning_cycle
        from agent_farm.shadow import KALSHI_T12, ensure_variants
        f = self.farm
        ensure_variants(f, NOW - 30 * 86400)
        from agent_farm.dreaming import dreaming
        dreaming(f.trading, now=NOW - 86400)
        self.assertEqual(f.q("SELECT * FROM approvals WHERE "
                             "kind='dreaming'"), [])
        for i in range(16):   # varied prices: exact bands stay thin
            close = NOW - (20 - i) * 900
            price = .30 + .03 * i
            numbers = {"vol_1h": .00005, "seconds_left": 700,
                       "close_ts": close,
                       "yes": {"ask": price, "ask_qty": 99,
                               "chance": .55, "edge": .04},
                       "no": {"ask": round(1.02 - price, 6),
                              "ask_qty": 99, "chance": .45, "edge": -.1}}
            f.ex("INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
                 "signal_ts,decision_ts,state,source,decision_price,"
                 "model_prob,edge,fill_ts,fill_price,quantity,dollars,"
                 "fee,exit_ts,exit_price,pnl,numbers,reason,created,"
                 "updated) VALUES(" + ",".join("?"*23) + ")",
                 (KALSHI_T12, "kalshi", "KXBTC15M-L%d-15" % i, "yes",
                  close, close - 700, "closed", "kalshi-recorded-book",
                  price, .55, .04, close - 640, price, 20, 10.0, .3,
                  close, 0.0, -0.4, json.dumps(numbers), "t",
                  close, close))
        learning_cycle(f, NOW)   # nothing typed
        adj = adjustment_for(f, KALSHI_T12,
                             {"symbol": "KXBTC15M-X-15", "lane": "kalshi",
                              "side": "yes", "price": .45, "edge": .04,
                              "vol_1h": .00005, "spread": .02,
                              "seconds_left": 700})
        self.assertLess(adj["size_factor"], 1.0, adj)
        self.assertIn("learning", get_home_state(f, now=NOW)
                      ["learning_plain"].lower())

    def test_history_reserve_and_duplicate_not_error(self):
        self.assertEqual(dict(KALSHI_LANE_RESERVES["history"])[3600], 12)
        self.assertEqual(dict(KALSHI_LANE_BUDGETS["history"])[3600], 16)
        for window, total in ((45, 9), (600, 74), (3600, 420)):
            self.assertLessEqual(
                sum(dict(r)[window] for r in KALSHI_LANE_RESERVES.values()),
                total)
        f = self.farm
        f.trading.heartbeat("watcher", "ok", "cycle", {"cycles": 41, "polls": 41}, now=NOW)
        f.trading.heartbeat("watcher", "ok", "poll write", {"errors": 0}, now=NOW + 1)
        counts = json.loads(f.one(
            "SELECT counts_json FROM lane_heartbeat WHERE "
            "lane='watcher'")["counts_json"])
        self.assertEqual(counts["cycles"], 41)


class HomeState(Case):
    def test_math_plain_fast(self):
        f = self.farm
        start_fake_money(f, 1000, start_watcher=False, now=NOW)
        self.pick(pnl=20.0, vault=5.0)
        self.pick(state="open", dollars=100.0, contracts=200,
                  filled=200, remaining=200, fee=0.0,
                  plan=json.dumps({"stop_loss_dollars": 35,
                                   "profit_dollars": 40}))
        f.ex("INSERT INTO kalshi_windows(ticker,close_ts,target,result)"
             " VALUES('KXBTC15M-T1-15',?,65000,NULL)", (NOW + 600,))
        f.ex("INSERT INTO kalshi_snapshots(ticker,ts,source,yes_bid,"
             "yes_ask,no_bid,no_ask,standin,coinbase,kraken) "
             "VALUES('KXBTC15M-T1-15',?,'live',.55,.57,.41,.43,65100,"
             "65100,65090)", (NOW,))
        f.ex("INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
             "yes_bids_json,no_bids_json) VALUES('KXBTC15M-T1-15',?,1,?,?)",
             (NOW - 10, json.dumps([[.55, 500]]),
              json.dumps([[.41, 500]])))
        f.trading.heartbeat("kalshi-15m", "ok", "checked", {}, now=NOW)
        f.trading.heartbeat("watcher", "ok", "checked",
                            {"cycles": 7}, now=NOW)
        t0 = time.perf_counter()
        h = get_home_state(f, now=NOW)
        self.assertLess(time.perf_counter() - t0, 0.3)
        self.assertAlmostEqual(h["cash"] + h["working"] + h["vault"],
                               h["worth"], places=2)
        from agent_farm.money import kalshi_taker_fee
        self.assertAlmostEqual(
            h["working"], 110.0 - kalshi_taker_fee(200, .55), places=4)
        self.assertEqual(h["open_trades"][0]["price_age_seconds"], 10.0)
        self.assertEqual(h["open_trades"][0]["valuation_state"],
                         "executable")
        self.assertEqual(h["eyes"]["bitcoin_price"], 65100)
        self.assertEqual(h["eyes"]["countdown_seconds"], 600)
        self.assertTrue(h["running"])
        trade = h["open_trades"][0]
        self.assertNotIn("KXBTC", trade["name"] + trade["plan"])
        self.assertIn("automatically", trade["plan"])
        for item in h["recent_activity"]:
            self.assertNotIn("KXBTC", item["text"])
        self.assertEqual(get_home_state(f.db, now=NOW)["worth"],
                         h["worth"])


if __name__ == "__main__":
    unittest.main()
