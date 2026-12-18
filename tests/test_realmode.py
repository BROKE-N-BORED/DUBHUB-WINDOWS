"""Real-money mode (Windows build): gates, signing, ledger
separation, parity seam, phone-deck restriction.

Everything here runs with mocked venue transports and a fake DPAPI
transform -- no network, no funded account, no real order. The
platform flag is simulated, exactly like the schtasks tests fake
the service manager. What is proved: the wiring (mode check -> lane
enablement -> typed confirmations -> permission check -> fresh
quote -> ledger-first record -> venue call), the signing schemes
against known-answer vectors, and that paper and real records can
never share a file.
"""
import base64
import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import keyvault, platform_layer, realexec, realmode
from agent_farm.real_ledger import RealLedger
from agent_farm.venue_coins import BinanceUSClient, KrakenClient
from agent_farm.venue_common import VenueError


def _fake_dpapi():
    """Stand-in for DPAPI: reversible, obviously not plaintext."""
    return (lambda b: b"DPAPI:" + base64.b64encode(b),
            lambda b: base64.b64decode(b[len(b"DPAPI:"):]))


class RealBase(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        protect, unprotect = _fake_dpapi()
        patches = [
            mock.patch.object(platform_layer, "IS_WINDOWS", True),
            mock.patch.object(keyvault, "_protect", protect),
            mock.patch.object(keyvault, "_unprotect", unprotect),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def save_key(self, venue, public="pub-id", secret=b"s3cret-value"):
        keyvault.put(self.data, venue, public, secret)

    def enable(self, lane, confirm_first=True):
        realmode.enable_lane(self.data, lane,
                             realmode.enable_phrase(lane))
        if confirm_first:
            realmode.confirm_first_order(
                self.data, lane, realmode.first_order_phrase(lane))


class ModeGateTests(RealBase):
    def test_fresh_install_is_paper(self):
        state = realmode.mode_state(self.data)
        self.assertEqual(state["mode"], "paper")
        self.assertIsNone(realmode.marker(self.data))

    def test_enable_needs_exact_typed_phrase(self):
        with self.assertRaises(realmode.NeedsConfirmation):
            realmode.enable_lane(self.data, "kalshi", "yes please")
        realmode.enable_lane(self.data, "kalshi",
                             "ENABLE REAL KALSHI")
        state = realmode.mode_state(self.data)
        self.assertTrue(state["lanes"]["kalshi"]["enabled"])
        self.assertFalse(state["lanes"]["coins"]["enabled"])
        mark = realmode.marker(self.data)
        self.assertIn("REAL MONEY MODE", mark["text"])
        self.assertEqual(mark["lanes"], ["kalshi"])

    def test_mode_refuses_off_windows(self):
        with mock.patch.object(realmode.platform_layer, "IS_WINDOWS",
                               False):
            with self.assertRaises(realmode.RealModeError):
                realmode.enable_lane(self.data, "kalshi",
                                     "ENABLE REAL KALSHI")

    def test_halt_blocks_and_persists(self):
        self.enable("kalshi")
        realmode.set_halt(self.data, True, "test")
        with self.assertRaises(realmode.RealModeError):
            realmode.check_order_allowed(self.data, "kalshi")
        self.assertTrue(realmode.mode_state(self.data)["halted"])

    def test_first_order_confirmation_is_a_separate_gate(self):
        realmode.enable_lane(self.data, "coins", "ENABLE REAL COINS")
        with self.assertRaises(realmode.NeedsConfirmation):
            realmode.check_order_allowed(self.data, "coins")
        realmode.confirm_first_order(self.data, "coins",
                                     "FIRST REAL ORDER COINS")
        realmode.check_order_allowed(self.data, "coins")


class VaultTests(RealBase):
    def test_secret_never_stored_in_plaintext(self):
        self.save_key("kraken", secret=b"TOPSECRET-VALUE-123")
        raw = (self.data / keyvault._FILE).read_bytes()
        self.assertNotIn(b"TOPSECRET-VALUE-123", raw)
        public_id, secret = keyvault.get(self.data, "kraken")
        self.assertEqual(secret, b"TOPSECRET-VALUE-123")
        self.assertEqual(public_id, "pub-id")
        self.assertNotIn("secret", json.loads(raw)["kraken"])

    def test_redaction_scrubs_secrets(self):
        self.save_key("kraken", secret=b"TOPSECRET-VALUE-123")
        out = realexec.redact("boom TOPSECRET-VALUE-123 boom",
                              self.data)
        self.assertNotIn("TOPSECRET", out)
        self.assertIn("***", out)


class SigningTests(unittest.TestCase):
    def test_kraken_known_answer(self):
        # Kraken's own published docs example.
        secret = ("kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWx"
                  "nyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg==")
        postdata = ("nonce=1616492376594&ordertype=limit&pair=XBTUSD"
                    "&price=37500&type=buy&volume=1.25")
        got = KrakenClient.sign("/0/private/AddOrder", postdata,
                                "1616492376594",
                                base64.b64decode(secret))
        self.assertEqual(
            got,
            "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8"
            "MPtnRfp32bAb0nmbRn6H8ndwLUQ==")

    def test_binance_known_answer(self):
        # Binance's own published docs example.
        secret = ("NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqq"
                  "M6A7H5fATj0j")
        query = ("symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC"
                 "&quantity=1&price=0.1&recvWindow=5000"
                 "&timestamp=1499827319559")
        got = BinanceUSClient.sign(query, secret.encode())
        self.assertEqual(
            got,
            "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b28"
            "38bd6b71")

    def test_kalshi_signature_verifies_against_public_key(self):
        from cryptography.hazmat.primitives.asymmetric import (
            padding, rsa)
        from cryptography.hazmat.primitives import hashes, \
            serialization
        from agent_farm.venue_kalshi import KalshiClient, sign
        key = rsa.generate_private_key(65537, 2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        sig = sign(key, 1700000000123, "POST",
                   "/trade-api/v2/portfolio/orders")
        key.public_key().verify(
            base64.b64decode(sig),
            b"1700000000123POST/trade-api/v2/portfolio/orders",
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                        salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256())
        client = KalshiClient("key-id", pem,
                              transport=lambda *a: (200, {}),
                              clock=lambda: 1700000000.0)
        self.assertEqual(client.key_id, "key-id")


class FakeTransport:
    """Records requests; answers from a route table."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        for needle, reply in self.routes:
            if needle in url:
                return reply(method, url, headers, body) \
                    if callable(reply) else reply
        raise AssertionError("unexpected URL %s" % url)


def kalshi_transport(order_reply=None):
    def book(method, url, headers, body):
        return 200, {"orderbook": {"yes": [[40, 10]], "no": [[55, 10]]}}
    def order(method, url, headers, body):
        sent = json.loads(body)
        assert sent["client_order_id"].startswith("dubhub-")
        assert sent["yes_price"] == 45
        assert sent["count"] == 10
        return 201, {"order": {"order_id": "K-ORDER-1",
                               "status": "resting"}}
    return FakeTransport([("/orderbook", book),
                          ("/portfolio/orders", order_reply or order),
                          ("/portfolio/balance",
                           (200, {"balance": 12345,
                                  "portfolio_value": 13000}))])


class ExecutionTests(RealBase):
    INTENT = {"lane": "kalshi", "venue": "kalshi",
              "symbol": "KXBTC15M-TEST", "contract_side": "yes",
              "action": "buy", "qty": 10, "price": 45,
              "dollars": 4.50, "pick_ref": "pick-1",
              "plan": {"max_price": 50}}

    def test_order_flows_through_every_gate(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        transport = kalshi_transport()
        with self.assertRaises(realmode.RealModeError):
            realexec.place_real_order(self.data, dict(self.INTENT),
                                      transport=transport)
        self.enable("kalshi", confirm_first=False)
        with self.assertRaises(realmode.NeedsConfirmation):
            realexec.place_real_order(self.data, dict(self.INTENT),
                                      transport=transport)
        realmode.confirm_first_order(self.data, "kalshi",
                                     "FIRST REAL ORDER KALSHI")
        row = realexec.place_real_order(self.data, dict(self.INTENT),
                                        transport=transport)
        self.assertEqual(row["venue_order_id"], "K-ORDER-1")
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["symbol"], "KXBTC15M-TEST")
        methods = [r[0] for r in transport.requests]
        self.assertEqual(methods, ["GET", "POST"])  # book, then order

    def _kalshi_pem(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(65537, 2048)
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())

    def test_stale_price_is_refused_before_any_order(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        self.enable("kalshi")
        intent = dict(self.INTENT)
        intent["plan"] = {"max_price": 42}  # fresh ask is 45
        transport = kalshi_transport()
        with self.assertRaises(realmode.RealModeError):
            realexec.place_real_order(self.data, intent,
                                      transport=transport)
        self.assertEqual([r[0] for r in transport.requests], ["GET"])
        led = RealLedger(self.data)
        try:
            self.assertEqual(led.orders(), [])
        finally:
            led.close()

    def test_unknown_outcome_halts_the_lane(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        self.enable("kalshi")

        def boom(method, url, headers, body):
            raise VenueError("kalshi", 0, "connection dropped")
        transport = kalshi_transport(order_reply=boom)
        with self.assertRaises(realmode.RealModeError):
            realexec.place_real_order(self.data, dict(self.INTENT),
                                      transport=transport)
        self.assertTrue(realmode.mode_state(self.data)["halted"])
        led = RealLedger(self.data)
        try:
            rows = led.orders()
            self.assertEqual(rows[0]["status"], "unknown")
        finally:
            led.close()

    def test_ledger_is_a_separate_file(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        self.enable("kalshi")
        realexec.place_real_order(self.data, dict(self.INTENT),
                                  transport=kalshi_transport())
        self.assertTrue((self.data / "agent-farm-real.db").exists())
        self.assertFalse((self.data / "agent-farm.db").exists())

    def test_idempotent_retry_is_one_order(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        self.enable("kalshi")
        intent = dict(self.INTENT)
        intent["client_order_id"] = "dubhub-fixed-1"
        transport = kalshi_transport()
        realexec.place_real_order(self.data, intent,
                                  transport=transport)
        realexec.place_real_order(self.data, intent,
                                  transport=transport)
        posts = [r for r in transport.requests if r[0] == "POST"]
        self.assertEqual(len(posts), 1)

    def test_binance_withdrawal_key_is_refused(self):
        self.save_key("binanceus", secret=b"binance-secret")

        def transport(method, url, headers, body):
            if "apiRestrictions" in url:
                return 200, {"enableWithdrawals": True,
                             "ipRestrict": True}
            if "bookTicker" in url:
                return 200, {"askPrice": "100.0", "bidPrice": "99.0"}
            return 200, {"orderId": 7, "status": "NEW"}
        realmode.enable_lane(self.data, "coins", "ENABLE REAL COINS")
        realmode.confirm_first_order(self.data, "coins",
                                     "FIRST REAL ORDER COINS")
        intent = {"lane": "coins", "venue": "binanceus",
                  "symbol": "BTCUSD", "side": "buy", "qty": 0.01,
                  "price": 100.0, "dollars": 1.0, "plan": {}}
        with self.assertRaises(realmode.RealModeError) as ctx:
            realexec.place_real_order(self.data, intent,
                                      transport=transport)
        self.assertIn("withdrawals ENABLED", str(ctx.exception))

    def test_kraken_order_construction(self):
        self.save_key("kraken",
                      secret=base64.b64encode(b"kraken-secret"))
        seen = {}

        def transport(method, url, headers, body):
            if "Depth" in url:
                return 200, {"error": [], "result": {"XXBTZUSD": {
                    "asks": [["100.0", "1", "1"]],
                    "bids": [["99.0", "1", "1"]]}}}
            seen["headers"] = headers
            seen["body"] = body.decode()
            assert "API-Sign" in headers
            return 200, {"error": [], "result": {"txid": ["TX-1"],
                                                 "descr": {}}}
        realmode.enable_lane(self.data, "coins", "ENABLE REAL COINS")
        realmode.confirm_first_order(self.data, "coins",
                                     "FIRST REAL ORDER COINS")
        intent = {"lane": "coins", "venue": "kraken",
                  "symbol": "XXBTZUSD", "side": "buy", "qty": 0.01,
                  "price": 100.0, "dollars": 1.0, "plan": {}}
        row = realexec.place_real_order(self.data, intent,
                                        transport=transport)
        self.assertEqual(row["venue_order_id"], "TX-1")
        self.assertIn("ordertype=limit", seen["body"])
        self.assertIn("userref=", seen["body"])

    def test_polymarket_via_injected_sdk(self):
        self.save_key("polymarket", secret=b"0x" + b"ab" * 32)
        realmode.enable_lane(self.data, "polymarket",
                             "ENABLE REAL POLYMARKET")
        realmode.confirm_first_order(self.data, "polymarket",
                                     "FIRST REAL ORDER POLYMARKET")
        posted = {}

        class FakeSDK:
            def create_order(self, args):
                posted["args"] = args
                return {"signed": True}

            def post_order(self, signed, order_type):
                posted["type"] = order_type
                return {"orderID": "PM-1", "status": "live",
                        "success": True}

        def transport(method, url, headers, body):
            return 200, {"asks": [{"price": "0.40", "size": "100"}],
                         "bids": [{"price": "0.38", "size": "100"}]}
        intent = {"lane": "polymarket", "venue": "polymarket",
                  "symbol": "12345", "side": "BUY", "qty": 10,
                  "price": 0.41, "dollars": 4.10,
                  "plan": {"max_price": 0.45}}
        row = realexec.place_real_order(
            self.data, intent, transport=transport,
            sdk_factory=lambda key, funder=None: FakeSDK())
        self.assertEqual(row["venue_order_id"], "PM-1")
        self.assertEqual(posted["args"]["price"], 0.41)
        self.assertEqual(posted["args"]["size"], 10.0)

    def test_stop_all_real_cancels_open_orders(self):
        self.save_key("kalshi", secret=self._kalshi_pem())
        self.enable("kalshi")
        canceled = []

        def transport(method, url, headers, body):
            if "/orderbook" in url:
                return 200, {"orderbook": {"yes": [[40, 10]],
                                           "no": [[55, 10]]}}
            if method == "DELETE":
                canceled.append(url)
                return 200, {"order": {"order_id": "K-ORDER-1",
                                       "status": "canceled"}}
            return 201, {"order": {"order_id": "K-ORDER-1",
                                   "status": "resting"}}
        realexec.place_real_order(self.data, dict(self.INTENT),
                                  transport=transport)
        summary = realexec.stop_all_real(self.data,
                                         transport=transport)
        self.assertTrue(summary["halted"])
        self.assertEqual(len(summary["canceled"]), 1)
        self.assertEqual(len(canceled), 1)


class ParitySeamTests(RealBase):
    """The decision layer is shared by construction: paper and real
    consume the same intent. This proves the seam -- the venue
    receives exactly the intent's symbol/side/qty/price, and the
    real ledger row mirrors the intent field-for-field; the ONLY
    added field is the venue's own order id."""

    def test_intent_to_venue_and_ledger_parity(self):
        self.save_key("kraken",
                      secret=base64.b64encode(b"kraken-secret"))
        realmode.enable_lane(self.data, "coins", "ENABLE REAL COINS")
        realmode.confirm_first_order(self.data, "coins",
                                     "FIRST REAL ORDER COINS")
        captured = {}

        def transport(method, url, headers, body):
            if "Depth" in url:
                return 200, {"error": [], "result": {"XXBTZUSD": {
                    "asks": [["50000.0", "1", "1"]],
                    "bids": [["49900.0", "1", "1"]]}}}
            from urllib.parse import parse_qs
            captured.update(parse_qs(body.decode()))
            return 200, {"error": [], "result": {"txid": ["TX-9"],
                                                 "descr": {}}}
        intent = {"lane": "coins", "venue": "kraken",
                  "symbol": "XXBTZUSD", "side": "buy", "qty": 0.02,
                  "price": 50000.0, "dollars": 1000.0,
                  "pick_ref": "pick-77", "plan": {"max_price": 50100}}
        row = realexec.place_real_order(self.data, intent,
                                        transport=transport)
        self.assertEqual(captured["pair"][0], intent["symbol"])
        self.assertEqual(captured["type"][0], intent["side"])
        self.assertEqual(float(captured["volume"][0]), intent["qty"])
        self.assertEqual(float(captured["price"][0]), intent["price"])
        for field in ("symbol", "side", "qty", "price", "dollars",
                      "pick_ref"):
            self.assertEqual(row[field], intent[field])
        self.assertEqual(row["venue_order_id"], "TX-9")


class PhoneDeckRestrictionTests(unittest.TestCase):
    def test_deck_has_no_real_order_route(self):
        import inspect
        from agent_farm import phone_deck
        src = inspect.getsource(phone_deck)
        routes = sorted(set(
            part for part in src.split('"') if part.startswith("/")))
        self.assertEqual(
            [r for r in routes if r.startswith("/api") or
             "order" in r or "real" in r], [])
        for word in ("realexec", "venue_", "place_real_order",
                     "keyvault"):
            self.assertNotIn(word, src)


class SeparationTests(unittest.TestCase):
    def test_paper_modules_never_import_real_path(self):
        import ast
        root = Path(__file__).parent.parent / "agent_farm"
        banned = {"realexec", "venue_kalshi", "venue_coins",
                  "venue_polymarket", "keyvault"}
        for name in ("trading.py", "core.py", "money.py",
                     "polymarket.py", "architecture.py"):
            tree = ast.parse((root / name).read_text())
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imported.add((node.module or "").split(".")[-1])
                elif isinstance(node, ast.Import):
                    imported.update(a.name.split(".")[-1]
                                    for a in node.names)
            self.assertFalse(imported & banned,
                             "%s imports %s" % (name, imported & banned))

    def test_only_realexec_imports_venue_clients(self):
        import ast
        root = Path(__file__).parent.parent / "agent_farm"
        venues = {"venue_kalshi", "venue_coins", "venue_polymarket"}
        offenders = []
        for path in root.glob("*.py"):
            if path.name in ("venue_kalshi.py", "venue_coins.py",
                             "venue_polymarket.py", "realexec.py",
                             "venue_common.py"):
                continue
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                mods = set()
                if isinstance(node, ast.ImportFrom):
                    mods.add((node.module or "").split(".")[-1])
                elif isinstance(node, ast.Import):
                    mods.update(a.name.split(".")[-1]
                                for a in node.names)
                if mods & venues:
                    offenders.append(path.name)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
