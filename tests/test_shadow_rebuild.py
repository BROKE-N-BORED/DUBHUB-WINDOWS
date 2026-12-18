"""Rebuilt shadow lanes: fees, Kalshi model, daily coins, proof.

Offline, fake/saved rows only. Entries stay held throughout and
no money table ever gains a row.
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import shadow
from agent_farm.control import proof_verdict
from agent_farm.core import Farm
from agent_farm.fees import fee_fraction, get_preset
from agent_farm.trading import fair_probability, taker_fee
from test_scouting import ScoutCase

NOW = 1_797_400_000.0
DAY = 86400


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.farm.set_setting("entries_hold", "1")


class Fees(Case):
    def test_dated_maker_taker_and_venue_match(self):
        b = get_preset("binanceus-advanced-tier1", "binanceus-usdt-daily")
        self.assertEqual((b["maker_pct"], b["taker_pct"]), (0.0, 0.02))
        self.assertEqual(b["accessed"], "2026-12-15")
        self.assertIn("binance.us/fees", b["source_url"])
        self.assertEqual(get_preset("kraken-pro-tier1")["taker_pct"], 0.80)
        self.assertEqual(get_preset("coinbase-advanced-intro")["maker_pct"],
                         0.50)
        self.assertAlmostEqual(fee_fraction(b, "taker"), 0.0002)
        with self.assertRaises(ValueError):
            get_preset("binanceus-advanced-tier1", "coinbase")
        with self.assertRaises(ValueError):
            get_preset("no-such-venue")
        typed = get_preset("kraken-pro-tier1", "kraken", taker_pct=0.6)
        self.assertIn("typed", typed["version"])

    def test_new_strategy_code_has_no_flat_fee(self):
        text = (Path(shadow.__file__).read_text()
                + Path(shadow.__file__).with_name("fees.py").read_text())
        self.assertNotIn("0.006", text)
        self.assertNotIn("spot_fee_pct", text)


class KalshiModel(Case):
    def test_settlement_average_variance(self):
        vol = 0.0002
        got = fair_probability(101.0, 100.0, 120, vol)
        z = math.log(1.01) / (vol * math.sqrt(80))   # T-40, not T
        self.assertAlmostEqual(got, .5 * (1 + math.erf(z / math.sqrt(2))))
        old = fair_probability(101.0, 100.0, 120, vol,
                               settlement_average=False)
        self.assertGreater(got, old)   # less sigma, less longshot love

    def test_tiny_correlated_sample_never_boosts(self):
        # #409 shape: 7 markets, model said 20% Up, Up always won.
        self.farm.trading.calibration_records = \
            lambda now=None, include_history=True: [
                {"source": "downloaded history", "market": "BTC",
                 "timeframe": "1h", "ticker": "H%d" % i, "ts": NOW - 7200,
                 "bucket": "15 to 60 minutes", "predicted_up": .2,
                 "outcome_up": 1} for i in range(7)]
        out = self.farm.trading.calibrated_probability(
            .172, side="yes", timeframe="1h", seconds_left=1800, now=NOW)
        self.assertEqual(out["markets"], 7)
        self.assertLessEqual(out["calibrated_prob"], .172)

    def test_pre_registered_shadow_fill_and_grading(self):
        close = NOW + 600
        window = {"ticker": "KXBTC15M-S", "event_ticker": "S",
                  "open_ts": close - 900, "close_ts": close,
                  "target": 100.0, "status": "open", "result": "",
                  "source": "recorded"}
        self.farm.trading.upsert_window(window)
        for i in range(60):
            ts = NOW - (59 - i) * 60
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ticker,ts,standin,source) "
                "VALUES('OLD',?,?,'live')",
                (ts, 100.0 + (i % 2) + (5.0 if i == 59 else 0)))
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
        shadow.shadow_cycle(self.farm, NOW, result)   # never twice
        rows = self.farm.q("SELECT * FROM shadow_picks "
                           "WHERE lane='kalshi'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "pending_fill")
        self.assertEqual(json.loads(rows[0]["numbers"])["calibration"],
                         "none")
        # Next recorded book: unconditional, best-ask quantity cap.
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,50,?,?)",
            ("KXBTC15M-S", NOW + 68, json.dumps([[.64, 500]]),
             json.dumps([[.35, 10]])))
        shadow.grade_kalshi_shadow(self.farm, NOW + 70)
        row = self.farm.q("SELECT * FROM shadow_picks")[0]
        self.assertEqual((row["state"], row["fill_price"],
                          row["quantity"]), ("open", .65, 10.0))
        self.assertLessEqual(row["dollars"], 10.0)
        self.farm.ex("UPDATE kalshi_windows SET result='yes',"
                     "settlement_ts=? WHERE ticker='KXBTC15M-S'",
                     (close + 60,))
        shadow.grade_kalshi_shadow(self.farm, close + 120)
        row = self.farm.q("SELECT * FROM shadow_picks")[0]
        self.assertEqual(row["state"], "closed")
        self.assertAlmostEqual(row["pnl"],
                               10 - 6.5 - taker_fee(10, .65))
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])
        self.assertEqual(self.farm.q("SELECT * FROM spot_fills"), [])
        self.assertEqual(self.farm.get_setting("entries_hold"), "1")


def bars(closes, start=1_700_000_000 - 1_700_000_000 % DAY):
    return [{"ts": start + i * DAY, "open": c, "high": c, "low": c,
             "close": c, "volume": 1.0} for i, c in enumerate(closes)]


class Coins(Case):
    def test_rules_exactly_as_tested(self):
        sma = bars([100.0] * 100 + [110.0] * 10 + [90.0] * 10)
        t = shadow.coin_trades(shadow.COIN_SMA, sma, sma[100]["ts"])[0]
        self.assertEqual((t["signal_ts"], t["fill_ts"], t["fill_price"],
                          t["exit_ts"], t["exit_price"]),
                         (sma[100]["ts"], sma[101]["ts"], 110.0,
                          sma[111]["ts"], 90.0))
        vol = bars([100.0] * 60 + [110.0] * 6 + [100.0] * 10)
        t = shadow.coin_trades(shadow.COIN_VOL, vol, vol[60]["ts"])[0]
        self.assertEqual((t["signal_ts"], t["fill_ts"], t["state"]),
                         (vol[60]["ts"], vol[61]["ts"], "closed"))
        self.assertEqual(t["exit_why"], "exit signal, next open")

    def test_lane_costs_source_and_no_money_rows(self):
        shadow.ensure_variants(self.farm, NOW)
        rows = bars([100.0] * 100 + [110.0] * 10 + [90.0] * 10)
        for b in rows:
            self.farm.ex("INSERT INTO shadow_daily_candles "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (shadow.COIN_SOURCE, "BTC", b["ts"], b["open"],
                          b["high"], b["low"], b["close"], 1.0))
        self.farm.ex("INSERT INTO shadow_lane_state VALUES(?,?,?,?,?)",
                     (shadow.COIN_SMA, "BTC", rows[100]["ts"], NOW, ""))
        shadow.coin_lane(self.farm, shadow.COIN_SMA, shadow.CORE3,
                         rows[-1]["ts"] + DAY)
        row = self.farm.q("SELECT * FROM shadow_picks "
                          "WHERE lane='coins'")[0]
        cost = 0.0002 + 0.0003        # Tier I taker + BTC buffer
        self.assertEqual(row["source"], "binanceus-usdt-daily")
        self.assertAlmostEqual(
            row["pnl"],
            round(1000 / 3 * (90 * (1 - cost) / (110 * (1 + cost)) - 1), 6))
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])

    def test_daily_fetch_is_ledgered_and_never_retries(self):
        shadow.ensure_schema(self.farm)
        self.farm.set_setting("shadow_binance_daily_fetch", "0")
        self.assertFalse(shadow.refresh_daily_one(self.farm, NOW)["ran"])
        self.farm.set_setting("shadow_binance_daily_fetch", "")
        calls = []

        def getter(url):
            calls.append(url)
            if "BTCUSDT" in url:
                raise RuntimeError("429")
            day = math.floor(NOW / DAY) * DAY
            return [[(day - DAY) * 1000, "10", "11", "9", "10.5", "3"]]
        self.assertIn("error", shadow.refresh_daily_one(
            self.farm, NOW, getter))
        out = shadow.refresh_daily_one(self.farm, NOW, getter)
        self.assertEqual(out["symbol"], "ETH")   # BTC not retried today
        self.assertEqual(len(calls), 2)


class Proof(Case):
    def test_real_numbers_never_qualify(self):
        shadow.ensure_variants(self.farm, NOW)
        shadow.ensure_variants(self.farm, NOW + 60)   # once only
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM strategy_registry")), 4)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM strategy_proof_records")), 5)
        coin = self.farm.one(
            "SELECT * FROM strategy_proof_records WHERE variant_id=?",
            (shadow.COIN_VOL,))
        self.assertEqual((coin["oos_trades"],
                          coin["expected_dollars_per_day"],
                          coin["expectancy_lower_bound"]), (95, 0.126, None))
        for variant in shadow.verdicts(self.farm):
            self.assertFalse(proof_verdict(self.farm, variant)[0])
            self.assertIn("no pre-declared proof bar",
                          proof_verdict(self.farm, variant)[1])
        # Even with meaningful bars typed in this test database,
        # dimes a day, no lower bound and a losing holdout refuse.
        for lane, trades, dollars in (("coins", 30, 1), ("kalshi", 100, 5)):
            self.farm.set_setting("proof_min_oos_trades_%s" % lane, trades)
            self.farm.set_setting(
                "proof_min_dollars_per_day_%s" % lane, dollars)
        for variant in shadow.verdicts(self.farm):
            ok, why, _ = proof_verdict(self.farm, variant)
            self.assertFalse(ok, why)


class Budget(ScoutCase):
    def test_held_broad_scouts_run_on_their_reserves(self):
        self.farm.set_setting("entries_hold", "1")
        r = self.t.poll_once(now=self.now)
        # The hold stops money, not data: the longer lane scouts
        # its page and three books on its own reserve (no settled
        # page, nothing tracked unresolved), and no pick or paper
        # row is created while entries are held.
        self.assertEqual([c[0] for c in self.client.calls],
                         ["main-open", "book", "series", "markets",
                          "book", "book", "book"])
        self.assertTrue(r.scout["ok"], r.scout)
        self.assertEqual(r.scout["books"], 3)
        self.assertEqual(r.fast.get("books", 0), 0)  # no 5m series
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])
        self.assertEqual(self.farm.q("SELECT * FROM kalshi_paper"), [])


if __name__ == "__main__":
    unittest.main()
