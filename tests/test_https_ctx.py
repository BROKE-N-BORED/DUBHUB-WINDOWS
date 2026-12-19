"""Shared HTTPS context (dubhub46, 2026-12-18).

The failure these tests pin down: the Windows build runs on a
bundled embeddable Python with no CA bundle and no access to the
Windows cert store, so every urllib HTTPS call failed with
CERTIFICATE_VERIFY_FAILED on the first real-PC run -- the app
opened, and Kalshi, Polymarket and the coin feeds all showed
broken. The fix is one shared context (certifi bundle when certifi
is importable) that every outbound HTTPS call routes through.
"""
import ssl
import sys
import unittest
import unittest.mock
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_farm import https_ctx


class _FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


class HttpsCtxTests(unittest.TestCase):
    def setUp(self):
        https_ctx._CONTEXT = None

    def tearDown(self):
        https_ctx._CONTEXT = None

    def test_context_uses_certifi_bundle_when_present(self):
        certifi = self._require_certifi()
        self.assertEqual(https_ctx.ca_bundle_path(), certifi.where())
        ctx = https_ctx.https_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        # The bundle was actually loaded into the context: a context
        # built from certifi's bundle holds its certificates, while
        # an empty/default one on this class holds none of them.
        stats = ctx.cert_store_stats()
        self.assertGreater(stats.get("x509", 0), 0)
        # One shared context, not a fresh one per call.
        self.assertIs(ctx, https_ctx.https_context())

    def test_context_falls_back_without_certifi(self):
        with unittest.mock.patch.dict(sys.modules,
                                      {"certifi": None}):
            https_ctx._CONTEXT = None
            self.assertIsNone(https_ctx.ca_bundle_path())
            self.assertIsInstance(https_ctx.https_context(),
                                  ssl.SSLContext)

    def test_urlopen_passes_context_for_https_only(self):
        seen = {}

        def fake_urlopen(request, **kwargs):
            seen["url"] = (request.full_url
                           if hasattr(request, "full_url")
                           else str(request))
            seen["kwargs"] = kwargs
            return _FakeResponse()

        original = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            req = urllib.request.Request("https://example.com/x")
            with https_ctx.urlopen(req, timeout=7):
                pass
            self.assertIs(seen["kwargs"].get("context"),
                          https_ctx.https_context())
            self.assertEqual(seen["kwargs"].get("timeout"), 7)

            seen.clear()
            req = urllib.request.Request("http://127.0.0.1:11434/api")
            with https_ctx.urlopen(req, timeout=3):
                pass
            self.assertNotIn("context", seen["kwargs"])
        finally:
            urllib.request.urlopen = original

    def test_no_bare_urlopen_left_in_https_modules(self):
        """Every raw-urlopen HTTPS site routes through https_ctx.

        The only urllib.request.urlopen calls left in the package
        are the shared helper itself and the localhost plain-HTTP
        model client (127.0.0.1, no TLS involved).
        """
        root = Path(__file__).parent.parent / "agent_farm"
        allowed = {"https_ctx.py", "core.py", "coordinator.py"}
        offenders = []
        for path in sorted(root.glob("*.py")):
            if path.name in allowed:
                continue
            if "urllib.request.urlopen(" in path.read_text(
                    encoding="utf-8"):
                offenders.append(path.name)
        self.assertEqual(offenders, [])

    def _require_certifi(self):
        try:
            import certifi
            return certifi
        except ImportError:
            self.skipTest("certifi not installed in this environment")


class WindowsPayloadGateTests(unittest.TestCase):
    def test_build_gate_names_certifi(self):
        import importlib.util
        script = (Path(__file__).parent.parent / "windows"
                  / "build_windows.py")
        spec = importlib.util.spec_from_file_location(
            "build_windows", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIn("certifi", module.REQUIRED_WHEELS)
        self.assertIn("certifi", module.DOWNLOAD_SPECS)
        payload = set(module.REQUIRED_PAYLOAD)
        self.assertIn("Lib/site-packages/certifi/__init__.py",
                      payload)
        self.assertIn("Lib/site-packages/certifi/cacert.pem",
                      payload)
        self.assertIn("app/agent_farm/https_ctx.py", payload)


if __name__ == "__main__":
    unittest.main()
