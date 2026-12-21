"""Paper money runs the test (Joshua, 2026-12-16). No network.

Unproven trades smaller but meaningful, proven full size, no-edge
/ benched / proven-negative / Emergency Stop still refuse, and a
pre-registered signal takes real paper money from the one main
allowance through Risk, fills on its next book and settles.
"""
import json, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import shadow
from agent_farm.control import (paper_capital_verdict, record_proof,
                                register_variant)
from agent_farm.core import Farm
from agent_farm.trading import taker_fee
from proof_fixture import qualify
from test_coin_campaigns import SPOT, scan
from test_entries_hold_proof import LIMITS, cand

NOW = 1_800_000_000.0


def pin_platform(farm, platform, amount=1000.0):
    """v2.4.0 per-platform accounts: give one platform the whole
    pot as its starting balance (the one-pot premise these
    sizing tests were written against) and the others zero, so
    the sizing math under test is unchanged."""
    from agent_farm.money import PLATFORMS
    farm.ex("CREATE TABLE IF NOT EXISTS platform_accounts("
            "platform TEXT PRIMARY KEY, start REAL NOT NULL,"
            "ts REAL NOT NULL)")
    for p in PLATFORMS:
        farm.ex("INSERT INTO platform_accounts(platform,start,ts)"
                " VALUES(?,?,?) ON CONFLICT(platform) DO UPDATE"
                " SET start=excluded.start",
                (p, amount if p == platform else 0.0, NOW))


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.p = self.farm.trading.picks
        self.p.save_settings(LIMITS); self.p.set_enabled(True)
        self.farm.set_setting("spot_loss_policy", "CUT_LOSSES")


class Evidence(Case):
    def test_no_record_stands_down_and_measured_record_sizes(self):
        # v2.4.8 replaced this test's old premise (an unproven
        # family still got a meaningful governor-fraction Kelly
        # size; a proven one got more).  Under the sizing
        # worker (sizing.py) a family with no measured record
        # stands down at $0 -- that stand-down is what let one
        # unproven Polymarket pick take a whole platform in
        # the 6406 failure -- and a family whose record earns a
        # positive lower bound is sized from that record.
        pin_platform(self.farm, "kalshi")
        none = self.p.evaluate([cand()], NOW)[0]["dollars"]
        self.assertEqual(none, 0.0)
        self.farm.ex("DELETE FROM dynamic_picks")
        record_proof(self.farm, "Dynamic swarm", 200, 0.05,
                     0.02, 5.0, data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees", now=NOW)
        sized = self.p.evaluate([cand()], NOW)[0]["dollars"]
        self.assertGreater(sized, 5.0)

    def test_no_edge_refused(self):
        rows = self.p.evaluate([cand(edge=0.01, calibrated_edge=0.01,
                                     min_edge=0.05)], NOW)
        self.assertEqual(rows, [])
        self.assertEqual(self.p.picks()[0]["state"], "refused")

    def test_benched_and_proven_negative_refused(self):
        register_variant(self.farm, "b1", "kalshi", "h", {"k": 1},
                         "BTC", "15m", "minute", "f", "s",
                         status="benched")
        self.assertFalse(paper_capital_verdict(
            self.farm, "b1", "kalshi", "15m")[0])
        register_variant(self.farm, "kalshi-btc-normal-curve-15m-v1",
                         "kalshi", "h", {"k": 1}, "BTC", "15m",
                         "minute", "f", "s")
        record_proof(self.farm, "kalshi-btc-normal-curve-15m-v1", 80,
                     -0.20, None, -5.0, data_snapshot_id="s",
                     fee_schedule_version="f")
        ok, why, n = paper_capital_verdict(
            self.farm, "kalshi-btc-normal-curve-15m-v1",
            "kalshi", "15m")
        self.assertFalse(ok)
        self.assertEqual(n["evidence_class"], "proven_negative")
        self.assertEqual(self.p.evaluate([cand()], NOW), [])

    def test_emergency_stop_blocks_new_paper(self):
        self.farm.set_setting("farm_stopped", "1")
        self.assertEqual(self.p.evaluate([cand()], NOW), [])
        self.assertEqual(self.p.picks()[0]["state"], "refused")

    def test_unproven_coin_campaign_meaningful_dynamic_bounds(self):
        pin_platform(self.farm, "coins")
        self.farm.spot.save_settings(SPOT)
        self.farm.spot.pick_loss_policy("CUT_LOSSES")
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        row = scan("BTC-USD", 45540.0, 1.266, 1.899, 916_000_000,
                   0.00002, strategy_evidence=None)
        row["ts"] = NOW
        self.farm.ex(
            "INSERT INTO spot_scans(ts,product,state,passed,price,"
            "bid,ask,spread_pct,volume_usd,atr_pct,spacing_pct,"
            "grid_ok,score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?,?)",
            (row["ts"], row["product"], row["state"], row["passed"],
             row["price"], row["bid"], row["ask"], row["spread_pct"],
             row["volume_usd"], row["atr_pct"], row["spacing_pct"],
             row["grid_ok"], row["score"], row["reasons"],
             json.dumps(row["detail"])))
        sized = self.p.coin_candidates([row], now=NOW, start=True)
        self.assertEqual(len(sized), 1)
        # Not the old $50/$75 choke and not dust.
        self.assertGreater(sized[0]["dollars"], 75.0)
        self.assertEqual(self.p.picks()[0]["state"], "open")
        self.assertEqual(len(self.farm.spot.campaigns()), 1)


class ShadowPaper(Case):
    def test_signal_through_risk_to_fill_and_settlement(self):
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        # v2.4.8: the shadow-Kalshi paper size comes from the
        # sizing worker, from the variant family's own measured
        # record (sizing.py); with no record the worker stands
        # the family down and no paper pick is created.  Seed
        # the per-$ proof records the worker reads for both
        # timing variants (positive, positive lower bound) and
        # the Kalshi platform's own cash, throwaway only.
        pin_platform(self.farm, "kalshi")
        for variant in (shadow.KALSHI_T12, shadow.KALSHI_T10):
            record_proof(self.farm, variant, 200, 0.05, 0.02,
                         5.0, data_snapshot_id="test-snapshot",
                         fee_schedule_version="test-fee-v1",
                         notes="per-$ sizing fixture: returns "
                         "per $1 staked after fees", now=NOW)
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
        self.assertEqual(out["kalshi"]["verdict"], "shadow_pick")
        self.assertEqual(len(out["paper"]["created"]), 1, out["paper"])
        paper = self.farm.q("SELECT * FROM dynamic_picks")[0]
        self.assertEqual((paper["lane"], paper["state"]),
                         ("shadow-kalshi", "pending"))
        self.assertGreater(paper["dollars"], 0)
        # One allowance: the pending paper is reserved cash.
        truth = self.p.money_truth(now)
        self.assertAlmostEqual(truth["reserved"], paper["dollars"],
                               places=2)
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", now + 68, json.dumps([[.64, 500]]),
             json.dumps([[.35, 500]])))
        shadow.shadow_cycle(self.farm, now + 70)
        paper = self.farm.q("SELECT * FROM dynamic_picks")[0]
        self.assertEqual((paper["state"], paper["avg_price"]),
                         ("open", .65))
        self.farm.ex("UPDATE kalshi_windows SET result='yes',"
                     "settlement_ts=? WHERE ticker='KXBTC15M-S'",
                     (close + 60,))
        shadow.shadow_cycle(self.farm, close + 120)
        paper = self.farm.q("SELECT * FROM dynamic_picks")[0]
        self.assertEqual(paper["state"], "settled")
        self.assertIsNotNone(paper["pnl"])
        self.assertAlmostEqual(self.p.money_truth(close + 120)
                               ["realized"], paper["pnl"], places=4)


class MainPaperFillGuard(Case):
    """The live defect, 2026-12-16: the shadow evidence fill is
    unconditional, and main paper chased it -- judged 58c, filled
    64c; judged 84c, filled 95c; both lost. The shadow row must
    keep that history; the money must recheck the actual fill."""

    def setUp(self):
        super().setUp()
        shadow.ensure_schema(self.farm)

    def _paper(self, lane, symbol, shadow_id, dollars, price=None,
               prob=None, edge=None):
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,model_prob,calibrated_prob,edge,dollars,"
            "max_loss,reason,numbers,external_id,plan,monitor_state) "
            "VALUES(?,?,?,?,?,'pending',?,?,?,?,?,?,?, '{}',?,"
            "'{}','HOLD')",
            (NOW, lane, symbol, "v", "yes" if lane == "shadow-kalshi"
             else "long", price, prob, prob, edge, dollars, dollars,
             "pending fixture", shadow_id))

    def _kalshi(self, symbol, decision, prob, fill, dollars=5.0,
                latency=60.0, quantity=15.0, depth=500.0):
        close = NOW + 600.0
        sid = self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,source,decision_price,"
            "model_prob,edge,fill_ts,fill_price,quantity,dollars,"
            "fee,numbers,reason,created,updated) VALUES(?,"
            "'kalshi',?,'yes',?,?,'open','kalshi-recorded-book',"
            "?,?,?,?,?,?,?,?,?,'shadow fixture',?,?)",
            (shadow.KALSHI_T10, symbol, close, NOW, decision, prob,
             prob - decision - 0.07 * decision * (1 - decision),
             NOW + latency, fill, quantity, 10.0,
             taker_fee(int(quantity), fill) if 0 < fill < 1 else 0.0,
             json.dumps({"fill_ask_qty": depth,
                         "latency_seconds": latency}), NOW, NOW))
        pid = self._paper("shadow-kalshi", symbol, sid, dollars,
                          decision, prob)
        return sid, pid

    def _row(self, table, row_id):
        return self.farm.one("SELECT * FROM %s WHERE id=?" % table,
                             (row_id,))

    def test_58_to_64_and_84_to_95_cannot_spend_shadow_unchanged(self):
        cases = [self._kalshi("KX-564", 0.58, 0.627646, 0.64),
                 self._kalshi("KX-593", 0.84, 0.898225, 0.95,
                              dollars=4.5, quantity=10.0)]
        before = [self._row("shadow_picks", sid) for sid, _ in cases]
        self.assertGreater(self.p.money_truth(NOW)["reserved"], 0)
        shadow.sync_shadow_paper(self.farm, NOW + 70)
        for (sid, pid), was in zip(cases, before):
            paper = self._row("dynamic_picks", pid)
            self.assertEqual(paper["state"], "no_fill")
            self.assertEqual(paper["remaining"], 0)
            self.assertEqual(paper["filled"] or 0, 0)
            self.assertIsNone(paper["avg_price"])
            self.assertIsNone(paper["pnl"])
            self.assertIn("3.00-cent bar", paper["reason"])
            self.assertIn("exact $", paper["reason"])
            role = self.farm.one(
                "SELECT * FROM dynamic_roles WHERE pick_id=? AND "
                "role='Paper Execution'", (pid,))
            self.assertEqual(role["verdict"], "refuse")
            self.assertLess(json.loads(role["numbers"])
                            ["edge_at_fill"], 0)
            # Evidence history is byte for byte what it was.
            self.assertEqual(self._row("shadow_picks", sid), was)
        self.assertIn("64.0 cents, up from 58.0 cents",
                      self._row("dynamic_picks", cases[0][1])["reason"])
        self.assertIn("95.0 cents, up from 84.0 cents",
                      self._row("dynamic_picks", cases[1][1])["reason"])
        # Both reservations are back in cash.
        self.assertEqual(self.p.money_truth(NOW + 70)["reserved"], 0)

    def test_good_fill_spends_and_thin_depth_is_partial(self):
        # Same 58c decision, the next book still at 58c: the
        # 3.06c edge clears the bar after the exact fee, but only
        # 3 contracts were really there.
        _sid, pid = self._kalshi("KX-GOOD", 0.58, 0.627646, 0.58,
                                 dollars=50.0, quantity=50.0, depth=50.0)
        shadow.sync_shadow_paper(self.farm, NOW + 70)
        paper = self._row("dynamic_picks", pid)
        self.assertEqual(paper["state"], "open")
        self.assertEqual(paper["filled"], 50)
        self.assertEqual(paper["avg_price"], 0.58)
        self.assertEqual(paper["fee"], taker_fee(50, 0.58))
        self.assertAlmostEqual(paper["dollars"],
                               50 * 0.58 + taker_fee(50, 0.58), places=6)
        self.assertLess(paper["dollars"], 50.0)   # rest released

    def test_late_or_impossible_book_cannot_spend(self):
        _s, late = self._kalshi("KX-LATE", 0.58, 0.627646, 0.50,
                                latency=181.0)
        _s, bad = self._kalshi("KX-BAD", 0.58, 0.627646, 1.0)
        shadow.sync_shadow_paper(self.farm, NOW + 200)
        self.assertEqual(self._row("dynamic_picks", late)["state"],
                         "no_fill")
        self.assertIn("181 seconds after the decision",
                      self._row("dynamic_picks", late)["reason"])
        self.assertEqual(self._row("dynamic_picks", bad)["state"],
                         "no_fill")
        self.assertIn("not between 0 and 100 cents",
                      self._row("dynamic_picks", bad)["reason"])

    def _coin(self, symbol, signal, fill_ts, fill_price,
              state="open"):
        sid = self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,source,decision_price,"
            "fill_ts,fill_price,quantity,dollars,numbers,reason,"
            "created,updated) VALUES(?,'coins',?,'long',?,?,?,?,"
            "?,?,?,?,?,?,'shadow fixture',?,?)",
            (shadow.COIN_VOL, symbol, signal, signal + shadow.DAY,
             state, shadow.COIN_SOURCE, 100.0, fill_ts, fill_price,
             1.0, 100.0,
             json.dumps({"taker_fee_fraction": 0.0002,
                         "taker_buffer_fraction": 0.0003,
                         "signal_close": 100.0}), NOW, NOW))
        return sid, self._paper("shadow-coins", symbol, sid, 50.0,
                                100.0)

    def test_coin_next_open_tested_guards_only(self):
        day = shadow.DAY
        signal = 1_799_971_200.0
        # The tested rule has no price-gap bar: a 30% overnight
        # open on the real next bar is the strategy being tested,
        # so it fills -- no edge is invented to refuse it.
        _s, good = self._coin("BTC", signal, signal + day, 130.0)
        _s, gap = self._coin("ETH", signal, signal + 2 * day, 101.0)
        _s, bad = self._coin("SOL", signal, signal + day, 0.0)
        # No fill bar at all, and a closed bar 3 days on proves
        # the tested next bar never came.
        _s, missing = self._coin("XRP", signal, None, None,
                                 state="pending_fill")
        self.farm.ex("INSERT INTO shadow_daily_candles VALUES("
                     "?,?,?,?,?,?,?,?)",
                     (shadow.COIN_SOURCE, "XRP", signal + 3 * day,
                      101.0, 101.0, 101.0, 101.0, 1.0))
        shadow.sync_shadow_paper(self.farm, signal + 5 * day)
        paper = self._row("dynamic_picks", good)
        self.assertEqual((paper["state"], paper["avg_price"]),
                         ("open", 130.0))
        self.assertAlmostEqual(paper["filled"],
                               50.0 / (130.0 * 1.0005), places=9)
        for pid, words in ((gap, "2.0 days after the signal bar"),
                           (bad, "not a positive price"),
                           (missing, "3.0 days after the signal")):
            paper = self._row("dynamic_picks", pid)
            self.assertEqual(paper["state"], "no_fill", paper)
            self.assertEqual(paper["remaining"], 0)
            self.assertIn(words, paper["reason"])


if __name__ == "__main__":
    unittest.main()
