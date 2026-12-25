"""Kalshi paper is paper money only: the crew, plan and monitor
are the real ones. No network.

Defect (XP, 2026-12-17): 17 shadow-kalshi records had no
core-crew entries at all, because create_shadow_paper wrote only
Sizing/Allocator and monitor_one only watched lane='kalshi'.
"""
import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import shadow
from agent_farm.picks import ROLES
from test_paper_money import Case


class RealPath(Case):
    def setUp(self):
        super().setUp()
        # v2.4.8: the shadow-Kalshi paper size comes from the
        # sizing worker, from the variant family's own measured
        # record (sizing.py); with no record the worker stands
        # the family down and no paper pick reaches the crew
        # these tests prove.  Seed the per-$ proof records the
        # worker reads for both timing variants (positive,
        # positive lower bound) and the Kalshi platform's own
        # cash, throwaway database only.
        from test_paper_money import pin_platform
        from agent_farm.control import record_proof
        pin_platform(self.farm, "kalshi")
        for variant in (shadow.KALSHI_T12, shadow.KALSHI_T10):
            record_proof(self.farm, variant, 200, 0.05, 0.02,
                         5.0, data_snapshot_id="test-snapshot",
                         fee_schedule_version="test-fee-v1",
                         notes="per-$ sizing fixture: returns "
                         "per $1 staked after fees",
                         now=1_800_000_000.0)

    def _cycle_pick(self):
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        now, close = 1_797_400_000.0, 1_797_400_600.0
        window = {"ticker": "KXBTC15M-S", "event_ticker": "S",
                  "open_ts": close - 900, "close_ts": close,
                  "target": 100.0, "status": "open", "result": "",
                  "source": "recorded"}
        self.farm.trading.upsert_window(window)
        for i in range(60):
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ticker,ts,standin,source) "
                "VALUES('OLD',?,?,'live')",
                (now - (59 - i) * 60,
                 100.0 + (i % 2) + (5.0 if i == 59 else 0)))
        book_id = self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", now + 8, json.dumps([[.59, 500]]),
             json.dumps([[.40, 500]])))
        result = {"snapshot": {"ticker": "KXBTC15M-S", "ts": now,
                               "standin": 106.0, "source": "live"},
                  "market": window,
                  "orderbook": {"id": book_id, "ticker": "KXBTC15M-S",
                                "receipt_ts": now + 8,
                                "yes": [[.59, 500]], "no": [[.40, 500]]}}
        out = shadow.shadow_cycle(self.farm, now, result)
        self.assertEqual(len(out["paper"]["created"]), 1, out["paper"])
        return now, close, window, \
            self.farm.q("SELECT * FROM dynamic_picks")[0]

    def test_crew_gates_plan_and_keeper_on_a_new_pick(self):
        _now, _close, _window, paper = self._cycle_pick()
        roles = self.farm.q(
            "SELECT role, verdict, numbers FROM dynamic_roles "
            "WHERE pick_id=? ORDER BY seq, id", (paper["id"],))
        self.assertEqual([r["role"] for r in roles], list(ROLES))
        verdicts = {r["role"]: r["verdict"] for r in roles}
        for role in ROLES[:-3]:
            self.assertEqual(verdicts[role], "pass", role)
        self.assertEqual(verdicts["Paper Execution"], "wait")
        self.assertEqual(verdicts["Grader"], "not_reached")
        self.assertEqual(verdicts["Memory/Dreaming"], "not_reached")
        for r in roles:
            self.assertNotIn(json.loads(r["numbers"]), ({}, None), r)
        plan = json.loads(paper["plan"])
        for key in ("dollars", "stop_loss_dollars", "profit_dollars",
                    "exit_seconds_left", "planned_sells_automatic"):
            self.assertIn(key, plan)
        self.assertGreater(plan["stop_loss_dollars"], 0)
        gaps = json.loads(self.farm.one(
            "SELECT gaps_json FROM trade_keepers WHERE pick_id=?",
            (paper["id"],))["gaps_json"])
        self.assertFalse([g for g in gaps if "Core crew" in g
                          or "No Exit Manager" in g], gaps)

    def test_open_pick_is_watched_by_the_same_monitor(self):
        now, _close, window, paper = self._cycle_pick()
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", now + 68, json.dumps([[.64, 500]]),
             json.dumps([[.35, 500]])))
        shadow.shadow_cycle(self.farm, now + 70)
        paper = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                              (paper["id"],))
        self.assertEqual(paper["state"], "open")
        snap = {"ticker": "KXBTC15M-S", "ts": now + 128,
                "standin": 106.0, "feeds": 3, "feeds_needed": 2}
        book = {"ticker": "KXBTC15M-S", "receipt_ts": now + 128,
                "yes": [[.64, 500]], "no": [[.35, 500]]}
        out = self.p.monitor_one(snap, window, book, now + 130,
                                 model={"prob": 0.9})
        self.assertEqual(out, [(paper["id"], "HOLD")])
        self.assertTrue(self.farm.q(
            "SELECT id FROM dynamic_roles WHERE pick_id=? AND "
            "role='Exit Manager' AND verdict='hold'", (paper["id"],)))
        # Its own stop, sold to real buyers in the book with fees,
        # not held blind to settlement.
        snap.update(ts=now + 188, standin=99.0)
        book = {"ticker": "KXBTC15M-S", "receipt_ts": now + 188,
                "yes": [[.30, 500]], "no": [[.69, 500]]}
        out = self.p.monitor_one(snap, window, book, now + 190,
                                 model={"prob": 0.35})
        self.assertEqual(out, [(paper["id"], "EXIT")])
        done = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                             (paper["id"],))
        self.assertEqual(done["state"], "settled")
        self.assertLess(done["pnl"], 0)
        self.assertGreater(done["exit_fee"], 0)

    def test_crew_can_refuse_before_money_is_reserved(self):
        shadow.ensure_schema(self.farm)
        now, close = 1_797_400_000.0, 1_797_400_600.0
        numbers = {"seconds_left": 600.0, "spot": 100.0,
                   "target": 100.0, "book_id": 1,
                   "book_receipt_ts": now + 5, "spot_ts": now,
                   "close_ts": close, "vol_1h": 0.01,
                   "yes": {"ask": .60, "ask_qty": 500,
                           "chance": .61, "edge": -.0068},
                   "no": {"ask": .41, "ask_qty": 500,
                          "chance": .39, "edge": -.037}}
        self.farm.ex(
            "INSERT INTO shadow_decisions VALUES(?,?,?,?,?,?)",
            (shadow.KALSHI_T10, "KX-BAD", str(close), now,
             "shadow_pick", json.dumps(numbers)))
        self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,source,decision_price,"
            "model_prob,edge,dollars,numbers,reason,created,updated) "
            "VALUES(?,'kalshi','KX-BAD','yes',?,?,'pending_fill',"
            "'kalshi-recorded-book',.60,.61,-.0068,10.0,?,"
            "'fixture',?,?)",
            (shadow.KALSHI_T10, close, now, json.dumps(numbers),
             now, now))
        intent = {"intent_key": "bad", "variant_id": shadow.KALSHI_T10,
                  "lane": "kalshi", "symbol": "KX-BAD", "side": "yes",
                  "price": .60, "signal_ts": close, "data_ts": now,
                  "correlation_group": "kalshi-btc-yes",
                  "capacity_dollars": 50.0, "expectancy_dollars": 1.0,
                  "max_loss_dollars": 50.0, "quantity": 80,
                  "spread": .01, "seconds_left": 600.0,
                  "invalidation": "x", "exit_plan": "x"}
        alloc = {"cycle_key": "t", "allocations": [{
            "intent_key": "bad", "dollars": 25.0, "risk_ok": True,
            "risk_reasons": [], "reason": "allocated",
            "numbers": {"room": {"cash": 900.0, "exposure": 300.0,
                                 "correlation": 100.0,
                                 "per_trade": 200.0,
                                 "evidence": 50.0}}}]}
        out = shadow.create_shadow_paper(self.farm, [intent], alloc, now)
        self.assertEqual(out["created"], [])
        self.assertIn("Strategy", " ".join(out["skipped"]))
        self.assertEqual(self.farm.q("SELECT id FROM dynamic_picks"), [])


if __name__ == "__main__":
    unittest.main()
