"""Analytics engine + walk-forward prediction model.  Offline:
synthetic settled windows/snapshots/minute closes only."""
import sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm import analytics as AN


class Analytics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.now = 1_800_000_000.0
        db = self.farm.db
        # 60 settled 15m windows, spot ends above target in 40.
        # Snapshots at ~10m left: spot already on the winning
        # side most of the time, so distance carries signal and
        # the market ask is set deliberately dull (0.5) so a real
        # model can beat it out-of-sample.
        closes, snaps, wins = [], [], []
        price = 100.0
        import math as _math
        for m in range(60 * 24):
            price *= 1.0001 * (1 + 0.001 * _math.sin(m * 1.7))
            closes.append((self.now - (60 * 24 - m) * 60, price))
        db.executemany("INSERT INTO btc_minute_closes(ts,close,source) "
                       "VALUES(?,?,?)",
                       [(t, c, "test") for t, c in closes])
        for i in range(60):
            close_ts = self.now - (60 - i) * 900
            up = i % 3 != 0
            target = 100.0
            spot = 101.0 if up else 99.0
            wins.append(("W%d" % i, "E%d" % i, close_ts - 900,
                         close_ts, target, "finalized",
                         "yes" if up else "no", spot, close_ts, 1,
                         "test"))
            snaps.append(("W%d" % i, close_ts - 600, spot, spot, None,
                          None, "[]", 0.48, 0.50, 0.50, 0.52, 0.5,
                          600, "test"))
        db.executemany("INSERT INTO kalshi_windows(ticker,event_ticker,"
                       "open_ts,close_ts,target,status,result,"
                       "expiration_value,settlement_ts,volume,source) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)", wins)
        db.executemany("INSERT INTO kalshi_snapshots(ticker,ts,standin,"
                       "coinbase,kraken,bitstamp,feeds_json,yes_bid,"
                       "yes_ask,no_bid,no_ask,last_price,seconds_left,"
                       "source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       snaps)
        db.commit()

    def test_dataset_and_walk_forward_fit(self):
        data = AN.window_dataset(self.farm, self.now)
        self.assertGreaterEqual(len(data), 50)
        out = AN.fit_predictor(self.farm, self.now, force=True)
        self.assertTrue(out["fitted"])
        self.assertGreater(out["train_n"], 0)
        self.assertGreater(out["test_n"], 0)
        self.assertIsNotNone(out["model_brier"])
        self.assertIsNotNone(out["market_brier"])

    def test_features_recorded(self):
        feats = AN.current_features(self.farm, "W59", self.now,
                                    spot=101.0, target=100.0)
        self.assertIsNotNone(feats["distance_pct"])
        self.assertIn("volatility", feats)
        rows = self.farm.q("SELECT * FROM analytics_features "
                           "WHERE ticker='W59'")
        self.assertEqual(len(rows), 1)

    def test_predict_names_market_when_unfitted(self):
        out = AN.predict_up(self.farm, 1.5, 600, 0.62, self.now)
        self.assertEqual(out["prob_up"], 0.62)
        self.assertFalse(out["beats_market"])


if __name__ == "__main__":
    unittest.main()
