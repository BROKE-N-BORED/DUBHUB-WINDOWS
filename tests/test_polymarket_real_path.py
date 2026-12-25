"""Polymarket paper is paper money only: the crew, plan and
monitor are the real ones. No network (the lane's fake getter).

Defect (XP, 2026-12-17): pick 1635, the first open Polymarket
paper trade, had only Eyes/Data, Analyst/Fair Value,
Fees/Liquidity, Sizing/Allocator and Exit Manager rows, because
PolymarketLane._create_paper wrote just those five labels after
Risk allocated -- no Coordinator, Data Check, Scanner, Market
State, Timeframe, Timing/Opportunity, Strategy, Accuracy/History,
Portfolio or Risk ever judged it before money was reserved, and
the open-trade check never wrote an Exit Manager monitor record.
"""
import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import polymarket as pm
from agent_farm.picks import ROLES
from test_polymarket_paper import Case, NOW, market


class RealPath(Case):
    def setUp(self):
        super().setUp()
        # These tests prove the per-pick crew and the Exit
        # Manager. Since the v2.4.2 merge the wired packet data
        # refuses the shared fixture market at the chance layer
        # (pinned in test_polymarket_paper), so no cycle would
        # ever reach the crew here. The fixture farm's packet
        # rows for this lane are cleared to isolate the crew --
        # the same isolation the refusal test below applies to
        # Risk's allocator.
        from agent_farm import packets as _packets
        _packets.ensure_packets(self.farm)
        self.farm.ex("DELETE FROM calibration_fits WHERE "
                     "lane='polymarket'")
        self.farm.ex("DELETE FROM base_rates WHERE "
                     "lane='polymarket'")
        # v2.4.8: the lane sizes through the sizing worker from
        # the GBM family's own measured record (sizing.py); with
        # no record the lane stands down and no pick reaches the
        # crew these tests prove.  Seed the per-$ proof record
        # the worker reads (positive, positive lower bound) and
        # the Polymarket platform's own starting cash, in this
        # throwaway database only.
        from agent_farm.control import record_proof
        record_proof(self.farm, pm.PAPER_VARIANT, 200, 0.15,
                     0.10, 5.0, data_snapshot_id="test-snapshot",
                     fee_schedule_version=pm.FEE_VERSION,
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees",
                     now=NOW)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for p in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (p, 1000.0 if p == "polymarket" else 0.0, NOW))

    def test_crew_gates_plan_and_keeper_on_a_new_pick(self):
        out = self.cycle(NOW)
        self.assertEqual(len(out["paper"]["created"]), 1, out["text"])
        pick = self.pick()
        self.assertEqual(pick["state"], "open")
        roles = self.farm.q(
            "SELECT role, verdict, numbers FROM dynamic_roles "
            "WHERE pick_id=? ORDER BY seq, id", (pick["id"],))
        seen = []
        for r in roles:
            if r["role"] not in seen:
                seen.append(r["role"])
        self.assertEqual(seen, list(ROLES))
        verdicts = {}
        for r in roles:
            verdicts[r["role"]] = r["verdict"]
            self.assertNotIn(json.loads(r["numbers"]), ({}, None), r)
        for role in ROLES:
            if role in ("Paper Execution", "Grader", "Memory/Dreaming"):
                continue
            self.assertEqual(verdicts[role], "pass", role)
        self.assertEqual(verdicts["Paper Execution"], "pass")
        self.assertEqual(verdicts["Grader"], "not_reached")
        self.assertEqual(verdicts["Memory/Dreaming"], "not_reached")
        plan = json.loads(pick["plan"])
        for key in ("dollars", "stop_loss_dollars", "profit_dollars",
                    "exit_seconds_left", "planned_sells_automatic"):
            self.assertIn(key, plan)
        self.assertGreater(plan["stop_loss_dollars"], 0)
        gaps = json.loads(self.farm.one(
            "SELECT gaps_json FROM trade_keepers WHERE pick_id=?",
            (pick["id"],))["gaps_json"])
        self.assertFalse([g for g in gaps if "Core crew" in g
                          or "No Exit Manager" in g], gaps)

    def test_open_pick_is_watched_by_the_exit_manager(self):
        self.cycle(NOW)
        pick = self.pick()
        self.assertEqual(pick["state"], "open")
        # Next check: a real book below the planned-sale bid is a
        # recorded HOLD from the Exit Manager, not silence.
        self.cycle(NOW + 300)
        pick = self.pick()
        self.assertEqual(pick["state"], "open")
        self.assertEqual(pick["monitor_state"], "HOLD")
        self.assertTrue(self.farm.q(
            "SELECT id FROM dynamic_roles WHERE pick_id=? AND "
            "role='Exit Manager' AND verdict='hold'", (pick["id"],)))
        # A real book at/above the plan's sale bid sells it, planned
        # and automatic, through the same monitor.
        self.book_ask = 0.99
        self.cycle(NOW + 600)
        pick = self.pick()
        self.assertEqual(pick["state"], "settled")
        self.assertGreater(pick["pnl"], 0)

    def test_crew_can_refuse_before_money_is_reserved(self):
        # A signal whose edge does not clear the bar: Strategy must
        # refuse inside _create_paper and no pick may be created.
        row = pm.parse_market(market())
        clean, score, reasons = pm.judge_market(row, NOW)
        self.lane._save_page([dict(row, clean=clean, score=score,
                                   skip_reasons=reasons)], NOW)
        self.farm.ex(
            "INSERT INTO polymarket_candidates VALUES(?,?,?,?,?,?,?,?,?,?)",
            (row["market_id"], NOW, row["question"], "yes", 0.50,
             0.40, 0.01, "candidate", "fixture candidate",
             json.dumps({"asset": "BTC"})))
        numbers = {"asset": "BTC", "kind": "above", "strike": 43000.0,
                   "days": 0.75, "robust_edge": 0.01, "yes_prob": 0.5,
                   "spot": 44000.0, "spot_ts": NOW - 60,
                   "vol_daily": 0.035, "vol_bars": 60,
                   "book_ask": 0.40, "book_depth": 500.0,
                   "book_spread": 0.02, "half_kelly_dollars": 30.0,
                   "shares": 80, "fee": 0.19, "min_order_size": 5}
        signal_id = self.farm.ex(
            "INSERT INTO polymarket_signals(ts,market_id,variant_id,"
            "state,side,outcome,token_id,question,asset,kind,strike,"
            "end_ts,spot,spot_ts,vol_daily,model_prob,decision_price,"
            "edge,fee_rate,fee_exponent,book_id,numbers,reason) "
            "VALUES(%s)" % ",".join("?" * 23),
            (NOW, row["market_id"], pm.PAPER_VARIANT, "pending_fill",
             "yes", "Yes", row["token_ids"][0], row["question"],
             "BTC", "above", 43000.0, row["end_ts"], 44000.0,
             NOW - 60, 0.035, 0.50, 0.40, 0.01, 0.01, 1, None,
             json.dumps(numbers), "fixture"))
        # _save_page wrote a snapshot but no order book; give the
        # signal a real saved book id for Eyes/Data.
        book_id = self.lane._save_book(
            row, {"token_id": row["token_ids"][0], "book_ts": NOW,
                  "bids": [[0.38, 500.0]], "asks": [[0.40, 500.0]],
                  "best_bid": 0.38, "best_ask": 0.40,
                  "tick_size": 0.01, "min_order_size": 5,
                  "neg_risk": 0, "last_trade_price": 0.39, "hash": ""},
            NOW)
        self.farm.ex("UPDATE polymarket_signals SET book_id=? "
                     "WHERE id=?", (book_id, signal_id))
        from agent_farm import risk as capital
        intent = capital.make_intent(
            intent_key="polymarket:test:%s" % signal_id,
            variant_id=pm.PAPER_VARIANT, lane=pm.LANE,
            symbol=row["market_id"], side="yes", price=0.40,
            fee_schedule_version=pm.FEE_VERSION,
            capacity_dollars=32.19, expectancy_dollars=1.0,
            expectancy_source="fixture, unproven",
            uncertainty_dollars=None, holding_days=0.75,
            data_ts=NOW - 60, max_data_age_seconds=pm.SPOT_MAX_AGE,
            correlation_group="polymarket-btc", signal_ts=NOW,
            signal_id=signal_id, max_loss_dollars=32.19,
            loss_policy="full_stake", quantity=80, fee_rate=0.01,
            fee_exponent=1, edge=0.01, base_edge_bar=pm.EDGE_BAR,
            model_prob=0.50, claimed_fee_dollars=0.19,
            fee_kind="taker", source="polymarket-clob-book",
            invalidation="the market resolves",
            exit_plan="settlement or a planned sale")
        intent["signal_id"] = signal_id
        # Isolate the crew: Risk's allocator is patched to a fixed
        # $25 pass, so only the per-pick crew can refuse this.
        from unittest import mock
        alloc_out = {"cycle_key": "polymarket-test", "allocations": [{
            "intent_key": intent["intent_key"], "dollars": 25.0,
            "risk_ok": True, "risk_reasons": [], "intent_id": None,
            "reason": "fixture allocation",
            "numbers": {"room": {"cash": 900.0,
                                 "shared_bet_context": 900.0,
                                 "own_capacity": 100.0},
                        "judged_edge_bar": pm.EDGE_BAR}}]}
        with mock.patch("agent_farm.risk.allocate",
                        return_value=alloc_out):
            out = self.lane._create_paper([intent], NOW)
        self.assertEqual(out[0], [])
        self.assertTrue(any("Strategy" in s for s in out[1]), out)
        self.assertIsNone(self.pick())
        self.assertEqual(self.farm.one(
            "SELECT state FROM polymarket_signals WHERE id=?",
            (signal_id,))["state"], "refused")


if __name__ == "__main__":
    unittest.main()
