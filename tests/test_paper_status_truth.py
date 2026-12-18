"""One cap truth in the heartbeat. Fake database only, no network.

Regression: dynamic test bounds ($800 deployable on a $1,000
allowance) left $854.99 of room and farm_full said "not
cap-blocked", while the idle-cash line re-worked the cap from the
old typed $75 correlation number underneath those bounds, minus
bought and reserved, and called the cash blocked on the words of a
saved refusal.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.plain import heartbeat_from_db, idle_cash_reason

NOW = 1_800_000_000.0
# The old typed numbers the dynamic bounds sit on top of.
TYPED = {"allowance": "1000", "per_trade": "50", "exposure": "200",
         "trade_loss_pct": "35", "profit_pct": "40",
         "correlation": "75", "vault_pct": "25"}


class CapTruth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.picks = self.farm.trading.picks
        self.picks.save_settings(TYPED)
        self.picks.set_enabled(True)
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        self.farm.set_setting("trading_recording", "1")
        # $45.01 actually bought and still open...
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,dollars,reason,numbers,filled,remaining,"
            "avg_price,fee) VALUES(?, 'kalshi-15m','KXBTC15M-T',"
            "'Dynamic swarm','yes','open',.45,50,'good after fees',"
            "'{}',100,100,.45,.01)", (NOW - 600,))
        # ...plus $100 reserved on a waiting pick: $145.01 deployable,
        # already far past the old typed $75 on its own.
        self.pending = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,dollars,reason,numbers) VALUES(?, 'kalshi-15m',"
            "'KXBTC15M-U','Dynamic swarm','yes','pending',100,"
            "'good after fees','{}')", (NOW - 300,))

    def cap_refusal(self):
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,state,"
            "reason,numbers) VALUES(?, 'coins','SOL-USD',"
            "'Dynamic swarm','refused',"
            "'shared cap: $0.01 room left','{}')", (NOW - 60,))

    def main_idle(self, heartbeat):
        return [b for b in heartbeat["books"]
                if b["key"] == "main"][0]["idle_reason"]

    def test_dynamic_room_beats_old_typed_cap_and_refusal_words(self):
        self.cap_refusal()
        self.assertNotIn("correlation", self.picks.settings())
        effective = self.picks.effective_limits()
        self.assertEqual((effective["exposure"], effective["correlation"]), (None, None))
        full = self.picks.farm_full_status(NOW)
        self.assertEqual(full["room"], 854.99)
        self.assertFalse(full["full"])
        self.assertIn("nothing qualified", full["text"])

        idle = idle_cash_reason(self.farm, NOW)
        self.assertIn("not cap-blocked", idle)
        self.assertIn("$854.99 of actual cash", idle)
        self.assertNotIn("Cash is blocked", idle)
        self.assertNotIn("already full", idle)

        heartbeat = heartbeat_from_db(self.farm, NOW)
        self.assertEqual(heartbeat["farm_full"]["room"], 854.99)
        self.assertFalse(heartbeat["farm_full"]["cap_blocked"])
        self.assertEqual(self.main_idle(heartbeat), idle)

    def test_truly_full_says_exact_room_everywhere(self):
        self.cap_refusal()
        # $795.01 deployable against the $800 dynamic bound.
        self.farm.ex("UPDATE dynamic_picks SET dollars=950 WHERE id=?",
                     (self.pending,))
        waiting = self.picks.farm_full_status(NOW, ["SOL-USD"])
        self.assertEqual(waiting["room"], 4.99)
        self.assertTrue(waiting["full"])

        idle = idle_cash_reason(self.farm, NOW)
        self.assertIn("Cash is blocked, not unwanted", idle)
        self.assertIn("only $4.99 of actual", idle)
        self.assertIn("$45.01 is actually bought", idle)

        # The heartbeat has no qualified-waiting list, but the room
        # is the same room, so it may not say the opposite.
        heartbeat = heartbeat_from_db(self.farm, NOW)
        self.assertEqual(heartbeat["farm_full"]["room"], 4.99)
        self.assertTrue(heartbeat["farm_full"]["cap_blocked"])
        self.assertTrue(heartbeat["farm_full"]["full"])
        self.assertIn("$4.99", heartbeat["farm_full"]["text"])
        self.assertIn("Farm full", heartbeat["farm_full"]["text"])
        self.assertEqual(self.main_idle(heartbeat), idle)

    def test_reserved_wording_stays_generic(self):
        idle = idle_cash_reason(self.farm, NOW)
        self.assertIn("set aside for open or waiting trades", idle)
        self.assertNotIn("buy prices", idle)


if __name__ == "__main__":
    unittest.main()
