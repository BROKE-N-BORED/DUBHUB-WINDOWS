"""Phone deck: QR byte-exact, whitelist canaries, token hardening,
served-script syntax, and the PC window wiring. Localhost only,
fake controls, no market and no real order anywhere."""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["AGENT_FARM_DISABLE_NOTIFICATIONS"] = "1"

from agent_farm import phone_deck as D
from agent_farm.qr import qr_matrix

CANARY = "CANARY-SECRET-9911"
TICKER = "KXBTC15M-26DEC171200-00"


def rich_state():
    now = time.time()
    trade = {"id": 123456789, "symbol": TICKER, "campaign_id": 44,
             "label": "Bitcoin up in 15 minutes " + TICKER,
             "lane": "kalshi", "lane_label": "Kalshi", "side": "Yes",
             "state": "open", "cost": 40.5, "worth": 38.25,
             "worth_note": "saved real buyers", "pnl": None,
             "ts": now - 600, "fees": 0.5, "waiting": 0.0,
             "bought": 40.5, "why": "Why: bought Yes at 40c.",
             "plan": "Plan: planned sells happen by themselves.",
             "detail": CANARY, "payload": CANARY, "stale": False}
    done = dict(trade, state="settled", pnl=-5.0, got_back=15.0,
                cost=20.0, label="Bitcoin up in 15 minutes")
    return {
        "snapshot_ts": now, "setup": True, "running": True,
        "stopped": False, "running_text": "Running by itself.",
        "watching": "Watching: Bitcoin $97,000.",
        "learning": "Learning has changed 1 setting so far.",
        "needs_you": "Nothing. Planned sells are automatic.",
        "started": 1000.0, "worth": 936.82, "cash": 847.62,
        "waiting": 0.0, "in_trades": 40.5, "vault": 48.7,
        "finished": 5.99, "open_result": -2.25, "fees": 12.0,
        "finished_summary": {"wins": 8, "losses": 16, "even": 0,
                             "win_total": 194.82, "loss_total": -188.83,
                             "net": 5.99, "vault_pct": 25,
                             "secret": CANARY},
        "reconciliation_problem": "", "prices_stale": False,
        "valuation_complete": True, "closed_waiting_count": 0,
        "counts": {"judged": 500, "refused": 400, "finished": 24,
                   "db_path": "/home/someone/" + CANARY},
        "open_trades": [trade] * 25,
        "finished_trades": [done] * 40,
        "refused": [dict(trade, state="refused")] * 15,
        "approvals": [{"id": 1, "detail": CANARY, "payload": CANARY}],
        "jobs": [{"title": "Catalog", "status": "done",
                  "summary": "Saved in /home/someone/out/" + CANARY,
                  "output": "/home/someone/out/" + CANARY}],
        "activity": ["Kalshi checked " + TICKER],
        "lanes": [{"key": "kalshi", "label": "Kalshi", "ok": True,
                   "when": "1m ago", "line": "checked",
                   "last_ts": now - 60, "raw": CANARY}],
        "visual": {"leads": [{"key": "kalshi", "name": "Kalshi",
                              "state": "alive", "doing": "Watching",
                              "detail": "checked", "last_check": now,
                              "counts": {"judged": 9},
                              "crew": [{"secret": CANARY}]}],
                   "lane_counts": {"all": {"judged": 500, "refused": 400,
                                           "finished": 24,
                                           "finished_result": 5.99},
                                   "polymarket": {"markets": 10,
                                                  "checks": 3,
                                                  "candidate_refused": 7},
                                   "gaps": {"judged": 2718}},
                   "windows": [{"ticker": TICKER, "secret": CANARY}]},
        "live_work": {"learning": ["Reviewed 1,000 records."],
                      "view": {"running": [], "choices": [
                          {"id": 987654321, "ts": now, "lane": "Kalshi",
                           "title": "Bitcoin", "state": "PASSED ON",
                           "why": "too dear " + TICKER,
                           "raw_state": CANARY}],
                          "crews": [], "logged": []}},
        "learning_view": {"review": {"ts": now, "total": 1000},
                          "cards": [{"name": "Cheap Kalshi",
                                     "pattern": "behind",
                                     "changed": "bar up",
                                     "facts": CANARY}],
                          "since": {"checked": 5, "applied": 2},
                          "lanes": [], "loss_plain": ""},
        "source": "/home/someone/" + CANARY, "eyes": {"secret": CANARY},
    }


class QrTests(unittest.TestCase):
    def test_qr_decodes_byte_exact(self):
        cv2 = pytest_import("cv2")
        np = pytest_import("numpy")
        url = "http://192.168.1.23:8766/?k=AbC_123-xyzTOKENtoken42"
        matrix = qr_matrix(url)
        self.assertIsNotNone(matrix)
        scale = 9
        img = np.full((len(matrix) * scale, len(matrix[0]) * scale),
                      255, dtype=np.uint8)
        for y, row in enumerate(matrix):
            for x, cell in enumerate(row):
                if cell:
                    img[y * scale:(y + 1) * scale,
                        x * scale:(x + 1) * scale] = 0
        text, _points, _ = cv2.QRCodeDetector().detectAndDecode(img)
        self.assertEqual(text, url)

    def test_unencodable_is_none_not_a_crash(self):
        self.assertIsNone(qr_matrix(""))
        self.assertIsNone(qr_matrix("x" * 500))


def pytest_import(name):
    try:
        return __import__(name)
    except ImportError:
        raise unittest.SkipTest(name + " not available")


class ProjectionTests(unittest.TestCase):
    def test_canaries_never_leave_the_pc(self):
        out = D.project_state(rich_state())
        blob = json.dumps(out, ensure_ascii=False)
        for bad in (CANARY, TICKER, "/home/", "payload", "symbol",
                    "123456789", "987654321"):
            self.assertNotIn(bad, blob)
        self.assertEqual(out["money"]["worth"], 936.82)
        self.assertEqual(out["money"]["cash"], 847.62)
        self.assertEqual(out["approvals_waiting"], 1)
        self.assertEqual(len(out["open_trades"]), D.CAPS["open_trades"])
        self.assertEqual(len(out["finished_trades"]),
                         D.CAPS["finished_trades"])
        self.assertEqual(len(out["refused"]), D.CAPS["refused"])
        self.assertEqual(out["lane_counts"]["gaps"]["judged"], 2718)

    def test_deck_reads_no_database_and_no_market(self):
        source = Path(D.__file__).read_text()
        imports = "\n".join(l for l in source.splitlines()
                            if l.startswith(("import ", "from ")))
        for bad in ("sqlite", "requests", "urllib.request", "core",
                    "trading", "picks", "spot", "polymarket",
                    "home_state", "visual_data"):
            self.assertNotIn(bad, imports)

    def test_page_is_textcontent_paced_and_honest(self):
        self.assertNotIn("inner" + "HTML", D.PAGE)
        self.assertIn("textContent", D.PAGE)
        self.assertIn("setInterval(poll, 3000)", D.PAGE)
        self.assertIn("Disconnected from the PC", D.PAGE)
        self.assertIn("This link is old or wrong", D.PAGE)
        self.assertIn("not live", D.PAGE)
        for tab in ("Home", "Trades", "Work", "Settings"):
            self.assertIn(">" + tab + "<", D.PAGE)
        # Emergency Stop control lives in Settings only.
        self.assertLess(D.PAGE.index('id="tab-settings"'),
                        D.PAGE.index('id="stop-go"'))
        self.assertEqual(D.PAGE.count('id="stop-go"'), 1)
        self.assertNotIn("http://", D.PAGE)
        self.assertNotIn("https://", D.PAGE)

    def test_served_script_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js = re.search(r"<script>(.*)</script>", D.PAGE, re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deck.js"
            path.write_text(js)
            done = subprocess.run([node, "--check", str(path)],
                                  capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.deck = D.PhoneDeck(controls={
            "refresh": lambda: self._hit("refresh"),
            "ask": lambda text: self._hit("ask", text),
            "stop": lambda: self._hit("stop"),
            "resume": lambda: self._hit("resume")})
        self.deck.set_snapshot(rich_state())
        self.deck.start(host="127.0.0.1", port=0)
        self.addCleanup(self.deck.stop)

    def _hit(self, name, *args):
        self.calls.append((name, args))
        return {"ok": True, "message": name + " done"}

    def call(self, method, path, body=None, token="keep", kind="application/json"):
        if token == "keep":
            token = self.deck.token
        if token is not None:
            path += "?k=" + token
        conn = http.client.HTTPConnection("127.0.0.1", self.deck.port,
                                          timeout=5)
        headers = {"Content-Type": kind} if body is not None else {}
        conn.request(method, path,
                     body=body if isinstance(body, (str, bytes))
                     else json.dumps(body) if body is not None else None,
                     headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def test_token_headers_and_routes(self):
        self.assertEqual(self.call("GET", "/state", token=None)[0].status, 403)
        self.assertEqual(self.call("GET", "/state", token="wrong")[0].status, 403)
        resp, data = self.call("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn("default-src 'none'",
                      resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn(b"DUBHUB", data)
        resp, data = self.call("GET", "/state")
        state = json.loads(data)
        self.assertEqual(state["money"]["worth"], 936.82)
        self.assertNotIn(CANARY, data.decode())
        self.assertEqual(self.call("GET", "/nope")[0].status, 404)
        self.assertEqual(self.call("PUT", "/state")[0].status, 405)
        self.assertIsNotNone(self.deck.status()["last_seen"])

    def test_controls_need_confirmation_and_caps(self):
        resp, _ = self.call("POST", "/stop", {})
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.calls, [])
        resp, data = self.call("POST", "/stop", {"confirm": True})
        self.assertTrue(json.loads(data)["ok"])
        self.assertEqual(self.calls, [("stop", ())])
        self.assertEqual(self.call("POST", "/ask",
                                   {"text": "x" * 501})[0].status, 400)
        self.assertEqual(self.call("POST", "/ask", {"text": "money?"},
                                   kind="text/plain")[0].status, 415)
        self.assertEqual(self.call("POST", "/ask",
                                   "x" * (D.POST_BODY_MAX + 1))[0].status,
                         413)
        self.assertEqual(self.call("POST", "/trade",
                                   {"confirm": True})[0].status, 404)

    def test_token_dies_with_the_session(self):
        old = self.deck.token
        self.deck.stop()
        self.assertNotEqual(self.deck.token, old)
        self.deck.start(host="127.0.0.1", port=0)
        self.assertNotEqual(self.deck.token, old)
        self.assertEqual(self.call("GET", "/state", token=old)[0].status,
                         403)

    def test_port_fallback_and_lan_only_clients(self):
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        taken = holder.getsockname()[1]
        deck = D.PhoneDeck()
        deck.start(host="127.0.0.1", port=taken)
        self.addCleanup(deck.stop)
        self.assertEqual(deck.port, taken + 1)
        self.assertTrue(D._client_allowed("192.168.1.9"))
        self.assertTrue(D._client_allowed("10.0.0.4"))
        self.assertTrue(D._client_allowed("127.0.0.1"))
        self.assertFalse(D._client_allowed("8.8.8.8"))
        self.assertFalse(D._client_allowed("not-an-ip"))


class WindowWiringTests(unittest.TestCase):
    def test_phone_button_snapshot_dialog_and_controls(self):
        from PySide6.QtWidgets import QApplication, QLabel
        from agent_farm import app as A
        from agent_farm.core import Farm
        qapp = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(A.Window, "_poll_trading",
                                  lambda w: None), \
                mock.patch.object(A.Window, "_poll_open_trades",
                                  lambda w: None), \
                mock.patch.object(A.Window, "_run_swarm_background",
                                  lambda w: False), \
                mock.patch.object(A.Window, "_turn_watcher_on_plain",
                                  lambda w: "Watcher stubbed."):
            window = A.Window(Farm(Path(tmp) / "data"))
            try:
                self.assertEqual(window.phone_btn.text(), "Phone")
                self.assertFalse(window.phone_deck.running)
                window.refresh_all()
                pushed = window.phone_deck.snapshot()
                self.assertTrue(pushed["ready"])
                self.assertEqual(pushed["snapshot_ts"],
                                 window.state["snapshot_ts"])
                # Questions only: a stop typed as a job changes nothing.
                refused = window._do_phone_control("ask", "stop everything")
                self.assertFalse(refused["ok"])
                self.assertFalse(window.state.get("stopped"))
                answer = window._do_phone_control(
                    "ask", "How is the fake money doing?")
                self.assertTrue(answer["ok"], answer)
                # Dialog on loopback, ephemeral: code + plain link.
                window.phone_deck.start(host="127.0.0.1", port=0)
                self.assertTrue(window._phone_dialog())
                qapp.processEvents()
                labels = window._phone_dialog_box.findChildren(QLabel)
                self.assertTrue(any(window.phone_deck.url in l.text()
                                    for l in labels))
                self.assertTrue(any(not l.pixmap().isNull()
                                    for l in labels if l.pixmap()))
                self.assertIn("No phone has connected",
                              window._phone_connected.text())
                stopped = window._do_phone_control("stop")
                self.assertTrue(stopped["ok"], stopped)
                self.assertTrue(window.state.get("stopped"))
                resumed = window._do_phone_control("resume")
                self.assertTrue(resumed["ok"], resumed)
                self.assertFalse(window.state.get("stopped"))
            finally:
                window.close()
                qapp.processEvents()


if __name__ == "__main__":
    unittest.main()
