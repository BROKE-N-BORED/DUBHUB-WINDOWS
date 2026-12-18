"""Independent QA regressions for the v2.1.0 visual fix pass.

Stale never looks live, closed markets cannot be replanned or
stopped, counts name exactly what they add, manual stops record
real exit fees, and every money surface reads the one unified
worth. Paper only, sockets blocked, isolated data.
"""
import json
import os
import socket
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["AGENT_FARM_DISABLE_NOTIFICATIONS"] = "1"

_real_connect = socket.socket.connect
def _blocked(self, address, *args, **kwargs):
    if isinstance(address, tuple) and str(address[0]) in (
            "127.0.0.1", "::1", "localhost", ""):
        return _real_connect(self, address, *args, **kwargs)
    raise OSError("network blocked in QA tests")
socket.socket.connect = _blocked
_real_create = socket.create_connection
def _blocked_create(address, *args, **kwargs):
    if isinstance(address, tuple) and str(address[0]) in (
            "127.0.0.1", "::1", "localhost", ""):
        return _real_create(address, *args, **kwargs)
    raise OSError("network blocked in QA tests")
socket.create_connection = _blocked_create

from PySide6.QtWidgets import QApplication  # noqa: E402
QAPP = QApplication.instance() or QApplication([])

from agent_farm.core import Farm  # noqa: E402
from agent_farm import visual as V  # noqa: E402
from agent_farm import visual_data as VD  # noqa: E402
from agent_farm.money import unified_money, start_fake_money  # noqa: E402
from agent_farm.plan_controls import plan_control  # noqa: E402

NOW = 1_797_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        start_fake_money(self.farm, 1000, start_watcher=False,
                         now=NOW - 86400)

    def beat(self, lane, status, last, detail="checked"):
        self.farm.ex(
            "INSERT OR REPLACE INTO lane_heartbeat"
            "(lane,last_check,last_ok,status,detail,counts_json) "
            "VALUES(?,?,?,?,?,?)",
            (lane, last, last, status, detail, "{}"))

    def pick(self, **kw):
        row = {"created": NOW - 7200, "lane": "kalshi",
               "symbol": "KXBTC15M-T", "rule": "R", "side": "yes",
               "group_key": "g", "state": "open", "price": .20,
               "edge": .05, "dollars": 21.0, "contracts": 100,
               "filled": 100, "remaining": 100, "avg_price": .20,
               "fee": 1.0, "numbers": "{}", "plan": "{}",
               "reason": "test", "pnl": 0.0, "vault": 0.0}
        row.update(kw)
        return self.farm.ex(
            "INSERT INTO dynamic_picks(%s) VALUES(%s)"
            % (",".join(row), ",".join("?" * len(row))),
            tuple(row.values()))

    def polymarket(self, bids):
        f = self.farm
        f.db.executescript(
            "CREATE TABLE IF NOT EXISTS polymarket_signals("
            "id INTEGER PRIMARY KEY,market_id TEXT,token_id TEXT,"
            "outcome TEXT,end_ts REAL,fee_rate REAL,fee_exponent REAL);"
            "CREATE TABLE IF NOT EXISTS polymarket_orderbooks("
            "id INTEGER PRIMARY KEY,ts REAL,market_id TEXT,"
            "token_id TEXT,outcome TEXT,bids_json TEXT,asks_json TEXT,"
            "best_bid REAL,best_ask REAL);")
        f.ex("INSERT INTO polymarket_signals VALUES"
             "(1,'m1','tok-no','No',?,0.05,1)", (NOW + 86400,))
        f.ex("INSERT INTO polymarket_orderbooks(ts,market_id,token_id,"
             "outcome,bids_json,asks_json) VALUES(?,'m1','tok-no',"
             "'No',?,'[]')", (NOW - 30, json.dumps(bids)))
        f.ex("INSERT INTO polymarket_orderbooks(ts,market_id,token_id,"
             "outcome,bids_json,asks_json) VALUES(?,'m1','tok-yes',"
             "'Yes',?,'[]')", (NOW - 20, json.dumps([[.95, 500]])))


class StaleIsNotLiveTests(Base):
    def snapshot(self, ts):
        f = self.farm
        f.ex("INSERT OR REPLACE INTO kalshi_windows(ticker,open_ts,"
             "close_ts,target,status,result) VALUES"
             "('KXBTC15M-T',?,?,45000,'active','')", (ts - 600, ts + 300))
        f.ex("INSERT INTO kalshi_snapshots(ticker,ts,standin,coinbase,"
             "kraken,bitstamp,yes_bid,yes_ask,no_bid,no_ask,source) "
             "VALUES('KXBTC15M-T',?,45020,45020,45021,45019,"
             ".60,.61,.39,.40,'live')", (ts,))

    def test_old_snapshot_has_no_live_sources(self):
        self.snapshot(NOW - 5100)          # 1h25m old, window ended
        live = VD.load_visual(self.farm, now=NOW)["live"]
        self.assertEqual(live["feeds_saved"], 3)
        self.assertEqual(live["feeds_live"], 0)
        self.assertFalse(live["fresh"])
        strip = V.LiveStrip()
        strip.set_data(live, False, False, NOW, NOW + 10)
        text = strip.plain()
        self.assertIn("Old saved price", text)
        self.assertIn("not live", text)

    def test_fresh_snapshot_is_live(self):
        self.snapshot(NOW - 30)
        live = VD.load_visual(self.farm, now=NOW)["live"]
        self.assertEqual(live["feeds_live"], 3)
        self.assertTrue(live["fresh"])

    def test_learning_behind_not_working(self):
        self.beat("kalshi-history", "ok", NOW - 5400)
        self.farm.db.executescript(__import__('agent_farm.learning',fromlist=['SCHEMA']).SCHEMA)
        self.farm.ex("INSERT INTO learning_outcomes(outcome_key,state) VALUES('a','closed')")
        self.pick(state="settled", pnl=5.0, outcome_ts=NOW - 6000,
                  remaining=0)
        data = VD.load_visual(self.farm, now=NOW)
        learning = [b for b in data["bases"]
                    if b["key"] == "learning"][0]
        self.assertEqual(learning["state"], "stale")
        self.assertIn("Behind", learning["doing"])
        records = [b for b in data["bases"]
                   if b["key"] == "records"][0]
        self.assertNotIn("Keeping", records["doing"])

    def test_stale_15m_not_hidden_by_fresh_scout(self):
        self.beat("kalshi-15m", "ok", NOW - 5400)
        self.beat("kalshi-longer", "ok", NOW - 30)
        lead = [l for l in VD.load_visual(self.farm, now=NOW)["leads"]
                if l["key"] == "kalshi"][0]
        self.assertEqual(lead["state"], "stale")

    def test_expired_pause_is_behind_future_pause_is_paused(self):
        self.beat("coins", "paused", NOW - 5400)
        self.farm.set_setting("spot_paused_until", str(NOW - 3600))
        lead = [l for l in VD.load_visual(self.farm, now=NOW)["leads"]
                if l["key"] == "coins"][0]
        self.assertEqual(lead["state"], "stale")
        self.farm.set_setting("spot_paused_until", str(NOW + 900))
        lead = [l for l in VD.load_visual(self.farm, now=NOW)["leads"]
                if l["key"] == "coins"][0]
        self.assertEqual(lead["state"], "paused")


class CountWordsTests(Base):
    def test_shield_names_passed_and_could_not_buy(self):
        for _ in range(3):
            self.pick(state="refused", remaining=0,
                      reason="Not enough edge after fees")
        self.pick(state="no_fill", remaining=0, fee=4.81,
                  reason="approved, book moved")
        data = VD.load_visual(self.farm, now=NOW)
        r = data["refused"]
        self.assertEqual((r["total"], r["passed"],
                          r["could_not_buy"]), (4, 3, 1))
        names = [g["name"] for g in r["groups"]]
        self.assertIn("Price not good enough after fees", names)
        self.assertFalse(any("edge" in n.lower() for n in names))
        shield = V.RefusedShield()
        shield.set_data(r)
        self.assertIn("3 passed on", shield.plain())
        self.assertIn("1 could not buy", shield.plain())
        counts = data["lane_counts"]["all"]
        self.assertEqual(counts["judged"],
                         counts["refused"] + counts["no_fill"]
                         + counts["open"] + counts["pending"]
                         + counts["finished"] + counts["other"])
        # The no-fill planned fee was never paid.
        self.assertEqual(unified_money(self.farm.db, now=NOW)["fees"],
                         0.0)

    def test_ev_words_plain_and_honest_about_old_trade(self):
        record = {"calibrated_prob": .28, "market_prob": .19,
                  "p_used": .213, "breakeven_prob": .201,
                  "ev_dollars": 1.20, "ev_if_market_right": -1.14,
                  "ev_if_model_right": 7.7, "saved": False,
                  "ev_basis": "held to the end"}
        text = V.ev_words(record)
        self.assertIn("28%", text)
        self.assertIn("21.3%", text)
        self.assertIn("was not saved", text)
        self.assertIn("1.2¢ a contract better", text)
        self.assertNotIn("edge", text.lower())
        self.assertNotIn("used to size it", text.lower())


class ClosedMarketTests(Base):
    def setUp(self):
        super().setUp()
        f = self.farm
        f.ex("INSERT OR REPLACE INTO kalshi_windows(ticker,open_ts,"
             "close_ts,target) VALUES('KXBTC15M-T',?,?,45000)",
             (NOW - 7200, NOW - 3600))
        self.pid = self.pick()

    def test_no_sliders_no_replan_no_stop(self):
        control = plan_control(self.farm, self.pid, now=NOW)
        self.assertEqual(control["kind"], "none")
        self.assertTrue(control["closed_waiting"])
        self.assertIn("nobody to sell to", control["why"])
        picks = self.farm.trading.picks
        out = picks.update_pick_plan(self.pid, {"profit_dollars": 5}, now=NOW)
        self.assertFalse(out["ok"])
        self.assertIn("closed", out["text"])
        out = picks.kill_pick_by_joshua(self.pid, now=NOW,
                                        by_joshua=True)
        self.assertFalse(out["ok"])
        self.assertIn("closed", out["reason"])
        row = self.farm.one("SELECT state FROM dynamic_picks "
                            "WHERE id=?", (self.pid,))
        self.assertEqual(row["state"], "open")   # untouched


class ManualStopFeeTests(Base):
    def test_polymarket_saved_book_stop_records_exit_fees(self):
        self.polymarket([[.50, 60], [.48, 60]])
        pid = self.pick(lane="polymarket", symbol="m1", side="no",
                        external_id=1,
                        external_kind="polymarket_signal",
                        price=.40, avg_price=.40, dollars=41.0)
        out = self.farm.trading.picks.kill_pick_by_joshua(
            pid, now=NOW, by_joshua=True)
        self.assertTrue(out.get("ok"), out)
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (pid,))
        self.assertEqual(row["state"], "settled")
        self.assertGreater(row["exit_fee"] or 0, 0)


class OneMoneyEverywhereTests(Base):
    def test_collision_fixture_same_worth_all_surfaces(self):
        f = self.farm
        # Coin campaign 1 and Polymarket signal 1 share a bare id.
        f.ex("INSERT INTO spot_campaigns(id,product,state,start_money,"
             "cash,vault,realized,fees,params,lots) VALUES"
             "(1,'BTC-USD','CLOSED',100,104.0,1.0,4.0,0.5,'{}','[]')")
        self.polymarket([[.50, 60], [.40, 20]])
        self.pick(lane="polymarket", symbol="m1", side="no",
                  external_id=1, external_kind="polymarket_signal",
                  price=.40, avg_price=.40, dollars=41.0)
        self.pick(state="pending", symbol="KXBTC15M-P", dollars=25.0,
                  fee=0.0, filled=0, remaining=0)
        self.pick(state="settled", pnl=10.0, vault=2.0, fee=1.0,
                  remaining=0, outcome_ts=NOW - 1000)
        self.pick(state="no_fill", fee=9.99, filled=0, remaining=0)
        m = unified_money(f.db, now=NOW)
        self.assertEqual(m["waiting"], 25.0)
        self.assertLess(m["in_trades"], 38.0)   # thin No, fees out
        self.assertAlmostEqual(m["reconciliation_mismatch"], 0.0,
                               places=4)
        self.assertNotIn(9.99, [m["fees"]])
        from agent_farm.home_state import get_home_state
        from agent_farm.plain import books_table, plain_summary
        from agent_farm.daily_report import daily_report
        from agent_farm.coordinator import Coordinator
        worths = {
            "unified": m["worth"],
            "home": get_home_state(f, now=NOW)["worth"],
            "books": books_table(f, now=NOW)[0]["worth_now"],
            "plain": plain_summary(f, now=NOW)["worth_now"],
            "daily": daily_report(f, now=NOW)["money_truth"]["worth"],
            "truth": f.trading.picks.money_truth(NOW)["worth"],
        }
        self.assertEqual(len(set(round(v, 4)
                                 for v in worths.values())), 1, worths)
        chat = Coordinator(f).answer_question("how is the money doing?")
        self.assertIn("$%.2f" % m["worth"], chat)


class SafetyAndRoutingTests(Base):
    def test_planned_sell_creates_no_approval(self):
        before = self.farm.one(
            "SELECT COUNT(*) n FROM approvals")["n"]
        out = self.farm.trading.exit_decision(
            "kalshi-pick:1", "kalshi", "kalshi-15m",
            reason="planned profit", now=NOW)
        self.assertEqual(out["action"], "exit")
        self.assertIsNone(out["approval_id"])
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) n FROM approvals")["n"], before)

    def test_no_twenty_dollar_floor(self):
        from agent_farm import ev
        self.assertTrue(ev.worth_trading(0.05))
        from agent_farm.kalshi_pairs import plan
        book = {"yes": [[.60, 50]], "no": [[.55, 50]],
                "ticker": "KXBTC15M-T"}
        # Asks come from the other side's bids: Yes 45c, No 40c.
        out = plan(book, 12.0, {"slippage_pct": 0.5,
                                "margin_pct": 0.5})
        self.assertIsNotNone(out)
        self.assertLess(out["total"], 20.0)

    def test_unknown_chat_makes_no_folder_output(self):
        from agent_farm.coordinator import Coordinator
        c = Coordinator(self.farm)
        out = c.submit_job("flibber the wobble sprocket please")
        text = str(out)
        self.assertIn("do not know", text.lower())
        jobs = self.farm.q("SELECT * FROM coord_jobs")
        for job in jobs:
            self.assertNotEqual(job["status"], "done")
            self.assertFalse(json.loads(job.get("outputs_json")
                                        or "[]"))

    def test_clean_pack_withholds_secret_shaped_file(self):
        from agent_farm.coordinator import Coordinator
        src = Path(self.tmp.name) / "project"
        src.mkdir()
        (src / "readme.txt").write_text("hello\n")
        fake = "sk-" + "A1b2C3d4" * 6
        (src / "config.txt").write_text("key = %s\n" % fake)
        c = Coordinator(self.farm)
        out = c.submit_job("make a clean pack", folder=str(src), output_dir=str(Path(self.tmp.name) / "out"))
        self.assertNotIn(fake, str(out))
        self.assertEqual(out.get("status"), "done", out)
        self.assertTrue(out.get("outputs"), out)
        for job in self.farm.q("SELECT * FROM coord_jobs"):
            self.assertNotIn(fake, str(dict(job)))
            for name in json.loads(job.get("outputs_json") or "[]"):
                path = Path(name)
                if path.suffix == ".zip" and path.exists():
                    with zipfile.ZipFile(path) as z:
                        self.assertFalse(any(
                            "config.txt" in n for n in z.namelist()))


class GeometryTests(Base):
    def test_hive_nodes_leave_label_room(self):
        data = VD.load_visual(self.farm, now=NOW)
        for big, size, nodes in ((False, (430, 300), data["leads"]),
                                 (True, (900, 520), data["bases"])):
            hive = V.HiveLive()
            hive.big = big
            hive.resize(*size)
            hive.set_data(nodes)
            hive.grab()
            self.assertTrue(hive._nodes)
            for x, y, r, node in hive._nodes:
                self.assertGreater(x, 40, node["key"])
                self.assertLess(x, size[0] - 40, node["key"])
                self.assertGreater(y, 55, node["key"])
                self.assertLess(y, size[1] - 35, node["key"])

    def test_torus_is_large(self):
        for i in range(160):
            close = NOW - i * 900
            self.farm.ex(
                "INSERT INTO kalshi_windows(ticker,open_ts,close_ts,"
                "target,result,expiration_value) VALUES(?,?,?,?,?,?)",
                ("KXBTC15M-%d" % i, close - 900, close, 45000,
                 "yes" if i % 2 else "no", 45100 if i % 2 else 44900))
        data = VD.load_visual(self.farm, now=NOW)
        chart = V.WindowsPanel()
        chart.resize(640, 340)
        chart.set_data(data["windows"])
        chart.mode = "Torus"
        chart.grab()
        xs = [x for x, _y, _r in chart._points]
        self.assertTrue(xs)
        self.assertGreater(max(xs) - min(xs), 240)


if __name__ == "__main__":
    unittest.main()
