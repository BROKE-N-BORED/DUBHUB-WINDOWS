"""Real hive, independent Risk, one allocator. Offline only.

Proven variants here are fixtures in throwaway databases, never a
claim that a real strategy is proven. The shadow lanes stay held
and unproven, exactly as live.
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import hive, risk, shadow
from agent_farm.control import record_proof, register_variant
from agent_farm.core import Farm
from agent_farm.fees import KALSHI_FEE_VERSION, get_preset
from agent_farm.trading import taker_fee

NOW = 1_797_400_000.0
DAY = 86400
PRESET = get_preset("binanceus-advanced-tier1", "binanceus-usdt-daily")


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")


class Hive(Case):
    def test_registry_and_duplicates_with_real_seconds(self):
        registry = hive.leads(self.farm)
        for lead in ("shadow-kalshi", "shadow-coins", "grading",
                     "learning", "records", "history", "risk",
                     "execution"):
            self.assertIn(lead, registry)
            self.assertEqual(registry[lead]["core_crew"],
                             list(hive.CORE_CREW))
        self.assertEqual(registry["learning"]["jobs"], 0)  # no claim
        written = []

        def work(item):
            time.sleep(0.01)
            return {"square": item["n"] ** 2}

        def record(results):
            written.append(threading.current_thread().name)
            return {"rows": len(results)}
        job = hive.run_job(
            self.farm, "grading", "squares",
            [{"key": str(n), "n": n} for n in range(8)], work,
            now=NOW, record=record)
        self.assertEqual(job["state"], "done")
        self.assertGreater(job["copies"], 1)
        rows = self.farm.q("SELECT * FROM hive_workers WHERE "
                           "job_id=?", (job["job_id"],))
        self.assertEqual({r["role"] for r in rows},
                         set(hive.CORE_CREW))
        workers = [r for r in rows if r["role"] == "work"]
        self.assertGreater(len({r["copy_index"] for r in workers}), 1)
        self.assertTrue(all(r["seconds"] > 0 for r in rows))
        self.assertTrue(all(r["seconds"] >= 0.01 for r in workers))
        # Single writer: workers computed elsewhere, the main
        # thread wrote every row and ran records.
        main = threading.current_thread().name
        self.assertEqual({r["written_by"] for r in rows}, {main})
        self.assertTrue(all(r["thread_name"] != main for r in workers))
        self.assertEqual(written, [main])
        self.assertEqual(json.loads(workers[0]["inputs"])["n"],
                         int(workers[0]["item_key"]))
        saved = self.farm.one("SELECT * FROM hive_jobs WHERE id=?",
                              (job["job_id"],))
        self.assertGreater(saved["copies"], 1)

    def test_safety_and_data_check_refusals_actually_stop(self):
        ran = []
        job = hive.run_job(
            self.farm, "risk", "stopped", [{"key": "a"}],
            lambda item: ran.append(item) or {},
            job_safety=lambda context, items: hive.Verdict(
                False, "Emergency Stop."))
        self.assertEqual((job["state"], ran), ("refused", []))
        roles = [r["role"] for r in self.farm.q(
            "SELECT role FROM hive_workers WHERE job_id=?",
            (job["job_id"],))]
        self.assertNotIn("work", roles)      # no templated rows
        self.assertNotIn("records", roles)
        job = hive.run_job(
            self.farm, "shadow-coins", "one-bad",
            [{"key": "BTC", "bars": 3}, {"key": "ETH", "bars": 0},
             {"key": "SOL", "bars": 2}],
            lambda item: ran.append(item["key"]) or {"ok": 1},
            data_check=lambda i: hive.Verdict(
                i["bars"] > 0, "%d bars" % i["bars"]),
            safety=lambda i: hive.Verdict(i["key"] != "SOL",
                                          "SOL is benched."),
            record=lambda results: {"rows": len(results)})
        self.assertEqual(ran, ["BTC"])       # bad items never worked
        self.assertEqual(set(job["refused"]), {"ETH", "SOL"})

    def test_workers_may_not_hold_the_database(self):
        farm = self.farm
        with self.assertRaises(ValueError):
            hive.run_job(farm, "grading", "bad", [{"key": "a"}],
                         lambda item: farm.q("SELECT 1"))


def qualify(farm, variant, lane, fee, timeframe):
    farm.set_setting("proof_min_oos_trades_%s" % lane, "50")
    farm.set_setting("proof_min_dollars_per_day_%s" % lane, "1")
    register_variant(farm, variant, lane, "test-hash", {"fixture": 1},
                     "test", timeframe, "minute", fee, "test-snap",
                     now=NOW)
    record_proof(farm, variant, 200, 0.05, 0.01, 5.0, 20.0, 10.0,
                 True, True, "test-snap", fee, "fixture only", NOW)


def kalshi_intent(**over):
    fee = taker_fee(200, 0.5)
    intent = risk.make_intent(
        intent_key="k1", variant_id="test-kalshi-v1", lane="kalshi",
        symbol="KXBTC15M-T", side="yes", price=0.5,
        fee_schedule_version=KALSHI_FEE_VERSION,
        capacity_dollars=100 + fee, expectancy_dollars=16.5,
        uncertainty_dollars=2.0, holding_days=0.5, data_ts=NOW,
        max_data_age_seconds=180, correlation_group="BTC",
        max_loss_dollars=100 + fee, loss_policy="full_stake",
        quantity=200, model_prob=0.6, claimed_fee_dollars=fee,
        fee_kind="taker", source="kalshi-recorded-book",
        invalidation="settlement", exit_plan="settlement")
    intent.update(over)
    return intent


def coin_intent(**over):
    intent = risk.make_intent(
        intent_key="c1", variant_id="test-coins-v1", lane="coins",
        symbol="ETH", side="long", price=100.0,
        fee_schedule_version=PRESET["version"],
        fee_preset_id="binanceus-advanced-tier1", fee_kind="taker",
        source="binanceus-usdt-daily", buffer_fraction=0.0003,
        capacity_dollars=200.0, expectancy_dollars=20.0,
        uncertainty_dollars=2.0, holding_days=10.0, data_ts=NOW,
        max_data_age_seconds=DAY, correlation_group="ETH",
        max_loss_dollars=200.0, loss_policy="CUT_LOSSES",
        claimed_fee_dollars=round(200 * 0.0002 * 2, 6),
        invalidation="exit signal", exit_plan="next open")
    intent.update(over)
    return intent


class Risk(Case):
    def setUp(self):
        super().setUp()
        qualify(self.farm, "test-kalshi-v1", "kalshi",
                KALSHI_FEE_VERSION, "15m")
        qualify(self.farm, "test-coins-v1", "coins",
                PRESET["version"], "1d")
        for key, value in (("dyn_allowance", 1000),
                           ("dyn_per_trade", 200),
                           ("dyn_exposure", 150),
                           ("dyn_correlation", 250),
                           ("risk_min_allocation_dollars", 25),
                           ("spot_loss_policy", "CUT_LOSSES"),
                           ("trading_daily_loss", "1")):
            self.farm.set_setting(key, value)

    def assess(self, intent):
        return risk.assess_intent(
            intent, risk.risk_context(self.farm, [intent], NOW))

    def test_risk_recomputes_and_refuses(self):
        ok = self.assess(kalshi_intent())
        self.assertTrue(ok["ok"], ok["reasons"])
        self.assertEqual(ok["numbers"]["recomputed_fee_dollars"],
                         taker_fee(200, 0.5))
        self.assertGreater(ok["numbers"]["break_even_probability"],
                           0.5)
        coin = self.assess(coin_intent())
        self.assertTrue(coin["ok"], coin["reasons"])
        self.assertGreater(coin["numbers"]["break_even_price"], 100)
        cases = [
            (kalshi_intent(expectancy_dollars=-1.0), "not above zero"),
            (kalshi_intent(data_ts=NOW - 3600), "seconds old"),
            (kalshi_intent(claimed_fee_dollars=0.0), "claimed fee"),
            (coin_intent(source="coinbase"), "fee preset refused"),
            (kalshi_intent(loss_policy="stop"), "full stake"),
        ]
        for intent, text in cases:
            verdict = self.assess(intent)
            self.assertFalse(verdict["ok"])
            self.assertIn(text, "; ".join(verdict["reasons"]))
        self.farm.set_setting("dyn_per_trade", "")
        self.assertTrue(self.assess(kalshi_intent())["ok"])  # legacy global never read
        self.farm.set_setting("entries_hold", "1")
        self.assertIn("Entries are held",
                      "; ".join(self.assess(kalshi_intent())["reasons"]))

    def test_one_cross_lane_cycle_best_first_then_zero_when_held(self):
        # Coin first in the list, Kalshi better $/day per dollar:
        # Kalshi is sized first; the coin remainder is under the
        # $/day proof bar and still paper-trades, because that bar
        # ranks evidence and never zeroes paper. A typed
        # daily-loss number changes nothing; it is never read.
        out = risk.allocate(self.farm, [coin_intent(), kalshi_intent()],
                            now=NOW, cycle_key="t1")
        by = {a["intent_key"]: a for a in out["allocations"]}
        self.assertEqual(by["k1"]["rank"], 1)
        self.assertAlmostEqual(by["k1"]["dollars"],
                               100 + taker_fee(200, 0.5))
        self.assertAlmostEqual(by["c1"]["dollars"], 200.0)  # own capacity, actual cash
        self.assertGreater(out["hive"]["copies"], 1)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM capital_intents")), 2)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM risk_decisions WHERE cycle_key='t1'")), 2)
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])
        self.farm.set_setting("entries_hold", "1")
        held = risk.allocate(self.farm,
                             [coin_intent(), kalshi_intent()],
                             now=NOW, cycle_key="t2")
        self.assertEqual([a["dollars"] for a in held["allocations"]],
                         [0.0, 0.0])
        self.assertTrue(all("Entries are held" in a["reason"]
                            for a in held["allocations"]))

    def test_correlation_cap_is_shared_across_the_cycle(self):
        self.farm.set_setting("dyn_exposure", 900)
        self.farm.set_setting("dyn_correlation", 120)
        a = coin_intent(intent_key="a", symbol="BTC",
                        correlation_group="BTC",
                        expectancy_dollars=30.0)
        b = coin_intent(intent_key="b", symbol="BTC",
                        correlation_group="BTC",
                        expectancy_dollars=25.0)
        out = risk.allocate(self.farm, [b, a], now=NOW, cycle_key="t3")
        by = {x["intent_key"]: x for x in out["allocations"]}
        self.assertEqual(by["a"]["dollars"], 200.0)
        self.assertEqual(by["b"]["dollars"], 100.0)  # same shared bet halves it, no fixed cap


class Shadow(Case):
    def setUp(self):
        super().setUp()
        self.farm.set_setting("entries_hold", "1")

    def test_coin_scan_duplicates_rules_and_visible_zero(self):
        shadow.ensure_variants(self.farm, NOW)
        start = 1_700_000_000 - 1_700_000_000 % DAY
        rows = [{"ts": start + i * DAY, "open": c, "high": c,
                 "low": c, "close": c}
                for i, c in enumerate([100.0] * 100 + [110.0] * 3)]
        for b in rows:
            self.farm.ex("INSERT INTO shadow_daily_candles "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (shadow.COIN_SOURCE, "BTC", b["ts"], b["open"],
                          b["high"], b["low"], b["close"], 1.0))
        self.farm.ex("INSERT INTO shadow_lane_state VALUES(?,?,?,?,?)",
                     (shadow.COIN_SMA, "BTC", rows[100]["ts"], NOW, ""))
        now = rows[-1]["ts"] + DAY
        out = shadow.shadow_cycle(self.farm, now)
        pick = self.farm.q("SELECT * FROM shadow_picks "
                           "WHERE lane='coins'")[0]
        # Exactly the tested rule: signal bar 100, next-bar open.
        self.assertEqual((pick["signal_ts"], pick["fill_ts"],
                          pick["fill_price"], pick["state"]),
                         (rows[100]["ts"], rows[101]["ts"], 110.0,
                          "open"))
        jobs = self.farm.q("SELECT * FROM hive_jobs WHERE "
                           "lead='shadow-coins'")
        self.assertTrue(jobs and all(j["copies"] > 1 for j in jobs))
        workers = self.farm.q("SELECT * FROM hive_workers WHERE "
                              "lead='shadow-coins' AND role='work'")
        self.assertTrue(all(r["seconds"] > 0 for r in workers))
        self.assertGreater(len({r["copy_index"] for r in workers}), 1)
        # Shadow recording stood; capital is a written $0.
        self.assertEqual(out["capital"]["dollars"], 0.0)
        reason = out["capital"]["allocations"][0]["reason"]
        self.assertIn("Entries are held", reason)
        self.assertIn("no fake allowance", reason)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM capital_allocations")), 1)
        self.assertIsNone(shadow.shadow_cycle(self.farm, now)["capital"])
        self.assertEqual(len(self.farm.q("SELECT * FROM shadow_picks")),
                         1)
        for table in ("dynamic_picks", "spot_fills", "spot_campaigns"):
            self.assertEqual(self.farm.q("SELECT * FROM %s" % table), [])

    def test_kalshi_lead_grading_lead_and_exact_fill(self):
        close = NOW + 600
        window = {"ticker": "KXBTC15M-S", "event_ticker": "S",
                  "open_ts": close - 900, "close_ts": close,
                  "target": 100.0, "status": "open", "result": "",
                  "source": "recorded"}
        self.farm.trading.upsert_window(window)
        for i in range(60):
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ticker,ts,standin,source) "
                "VALUES('OLD',?,?,'live')",
                (NOW - (59 - i) * 60,
                 100.0 + (i % 2) + (5.0 if i == 59 else 0)))
        book_id = self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", NOW + 8, json.dumps([[.59, 500]]),
             json.dumps([[.40, 500]])))
        result = {"snapshot": {"ticker": "KXBTC15M-S", "ts": NOW,
                               "standin": 106.0, "source": "live"},
                  "market": window,
                  "orderbook": {"id": book_id, "ticker": "KXBTC15M-S",
                                "receipt_ts": NOW + 8,
                                "yes": [[.59, 500]], "no": [[.40, 500]]}}
        out = shadow.shadow_cycle(self.farm, NOW, result)
        self.assertEqual(out["kalshi"]["verdict"], "shadow_pick")
        self.assertEqual(out["kalshi"]["hive"]["lead"], "shadow-kalshi")
        # v2.4.8: the shadow-Kalshi paper size comes from the
        # sizing worker (sizing.py) in the main thread.  This
        # farm has no Kalshi platform account started, so the
        # worker stands the family down before any intent
        # reaches Risk: no capital cycle at all, and the
        # stand-down reason is recorded on the decision's
        # numbers (the shadow record itself still stands).
        self.assertIsNone(out["capital"])
        self.assertIsNone(out["kalshi"]["intent"])
        decided = self.farm.one(
            "SELECT numbers FROM shadow_decisions WHERE "
            "variant_id=?", (out["kalshi"]["variant_id"],))
        self.assertIn("not started",
                      json.loads(decided["numbers"])
                      ["sizing_refusal"])
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", NOW + 68, json.dumps([[.64, 500]]),
             json.dumps([[.35, 10]])))
        shadow.grade_kalshi_shadow(self.farm, NOW + 70)
        row = self.farm.q("SELECT * FROM shadow_picks")[0]
        self.assertEqual((row["state"], row["fill_price"],
                          row["quantity"]), ("open", .65, 10.0))
        self.farm.ex("UPDATE kalshi_windows SET result='yes',"
                     "settlement_ts=? WHERE ticker='KXBTC15M-S'",
                     (close + 60,))
        shadow.grade_kalshi_shadow(self.farm, close + 120)
        row = self.farm.q("SELECT * FROM shadow_picks")[0]
        self.assertEqual(row["state"], "closed")
        self.assertAlmostEqual(row["pnl"],
                               10 - 6.5 - taker_fee(10, .65))
        self.assertEqual({r["job"] for r in self.farm.q(
            "SELECT job FROM hive_jobs WHERE lead='grading'")},
            {"kalshi-shadow-fills", "kalshi-shadow-settled"})
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])
        self.assertEqual(self.farm.q("SELECT * FROM spot_fills"), [])


if __name__ == "__main__":
    unittest.main()
