"""v2.4.13: fetch robustness -- a transient transport failure is
retried inside the same budget, and a reply cut short is one
shaped failure everywhere.

The XP record these tests encode (2026-12-24): the Kalshi
longer lane's one open-markets page is 596,301 bytes for 318
markets; it failed 10 of 278 completed attempts that day (read
timeouts, plus IncompleteReads that escaped the getter raw and
left their ledger rows "attempted" forever), and 23 of 122
Polymarket discovery pages failed, nearly all connection
resets and stalls while the machine sat idle. With one attempt
per check, each transient hit cost a whole due cycle. The 15m
lane recovered quickly because its page is 2,112 bytes.

All offline: fake getters, fake clocks, a fake urlopen.
"""
import http.client
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from agent_farm import https_ctx, polymarket as pm, trading
from agent_farm.trading import (KALSHI_BASE, PublicDataError,
                                RateLimitedGetter)
from test_polymarket import FakeFarm

NOW = 1_800_000_000.0
KALSHI_PAGE = (KALSHI_BASE + "/markets?series_ticker=KXBTCD"
               "&status=open&limit=1000")
GAMMA_PAGE = pm.GAMMA_BASE + "/markets?limit=100"


class StubStore:
    """The data-store shape RateLimitedGetter._store calls."""

    def __init__(self):
        self.outcomes = []
        self._next_id = 0

    def _provider_request(self, host, ts, lane, url):
        self._next_id += 1
        return self._next_id

    def _provider_request_outcome(self, ledger_id, outcome, detail):
        self.outcomes.append((outcome, str(detail)))

    def _provider_paused_until(self, host):
        return 0.0

    def _provider_cache_get(self, url, now):
        return None

    def _provider_cache_put(self, url, ts, ttl, out):
        pass


class KalshiRetryCase(unittest.TestCase):
    def getter(self, fn, wall):
        return RateLimitedGetter(
            getter=fn,
            sleeper=lambda n: wall.__setitem__(0, wall[0] + n),
            clock=lambda: wall[0], wall_clock=lambda: wall[0],
            jitter=lambda: 0)

    def test_transient_timeout_retried_then_succeeds(self):
        wall, calls = [NOW], []

        def fn(url):
            calls.append(url)
            if len(calls) == 1:
                raise urllib.error.URLError("timed out")
            return {"markets": []}

        g = self.getter(fn, wall)
        with g.kalshi_lane("longer"):
            out = g(KALSHI_PAGE)
        self.assertEqual(out, {"markets": []})
        self.assertEqual(len(calls), 2)

    def test_incomplete_read_retried_and_ledger_outcome_recorded(self):
        wall, calls = [NOW], []
        store = StubStore()

        def fn(url):
            calls.append(url)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"partial", 100)
            return {"markets": []}

        g = self.getter(fn, wall)
        g.bind_data_store(store)
        with g.kalshi_lane("longer"):
            out = g(KALSHI_PAGE)
        self.assertEqual(out, {"markets": []})
        self.assertEqual(len(calls), 2)
        # The cut-short attempt is recorded as an error with its
        # cause -- never left "attempted" -- and the retry's
        # success is recorded after it.
        self.assertEqual([o for o, _d in store.outcomes],
                         ["error", "ok"])
        self.assertIn("IncompleteRead", store.outcomes[0][1])

    def test_persistent_transient_failure_is_bounded(self):
        wall, calls = [NOW], []

        def fn(url):
            calls.append(url)
            raise urllib.error.URLError("timed out")

        g = self.getter(fn, wall)
        with g.kalshi_lane("longer"):
            with self.assertRaises(PublicDataError) as c:
                g(KALSHI_PAGE)
        self.assertFalse(c.exception.rate_limited)
        self.assertFalse(c.exception.budget)
        self.assertEqual(len(calls), trading.KALSHI_GET_ATTEMPTS)

    def test_429_never_retried(self):
        wall, calls = [NOW], []

        def fn(url):
            calls.append(url)
            raise urllib.error.HTTPError(url, 429, "no", {}, None)

        g = self.getter(fn, wall)
        with g.kalshi_lane("longer"):
            with self.assertRaises(PublicDataError) as c:
                g(KALSHI_PAGE)
        self.assertTrue(c.exception.rate_limited)
        self.assertEqual(len(calls), 1)

    def test_http_500_never_retried(self):
        wall, calls = [NOW], []

        def fn(url):
            calls.append(url)
            raise urllib.error.HTTPError(url, 500, "no", {}, None)

        g = self.getter(fn, wall)
        with g.kalshi_lane("longer"):
            with self.assertRaises(urllib.error.HTTPError):
                g(KALSHI_PAGE)
        self.assertEqual(len(calls), 1)


class FakeResponse:
    """http.client's read contract, faked: read() with no amount
    reads to the end of the body; read(amt) returns one chunk at
    a time and b"" at the end -- including for a body that ends
    short of its Content-Length, which a chunked read returns
    silently (verified against CPython's http.client)."""

    def __init__(self, chunks, headers=None):
        self._chunks = list(chunks)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, amt=None):
        if amt is None:
            body = b"".join(self._chunks)
            self._chunks = []
            return body
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return NOW

    def sleep(self, seconds):
        self.now += seconds


class DripResponse(FakeResponse):
    """Every read costs the clock 11 seconds and yields one
    small chunk: a slow-drip body."""

    def __init__(self, clock, chunks):
        super().__init__(chunks)
        self.clock = clock

    def read(self, amt=None):
        self.clock.now += 11.0
        return super().read(amt)


class HttpGetJsonCase(unittest.TestCase):
    def fetch(self, response, clock=None):
        seen = {}

        def fake_urlopen(req, timeout=None, **kwargs):
            seen["timeout"] = timeout
            return response

        with mock.patch.object(https_ctx, "urlopen", fake_urlopen):
            if clock is None:
                return trading.http_get_json("https://x.test/feed"), seen
            with mock.patch.object(trading, "time", clock):
                return trading.http_get_json("https://x.test/feed"), seen

    def test_chunked_body_parses_and_socket_bound_stays_15(self):
        out, seen = self.fetch(FakeResponse(
            [b'{"a":', b"1", b"}"], {"Content-Length": "7"}))
        self.assertEqual(out, {"a": 1})
        self.assertEqual(seen["timeout"], 15.0)

    def test_slow_drip_is_cut_at_the_whole_budget(self):
        clock = FakeClock()
        resp = DripResponse(clock, [b'{"a":', b"1", b"}",
                                    b" ", b" ", b" "])
        with mock.patch.object(https_ctx, "urlopen",
                               lambda req, timeout=None, **kw: resp):
            with mock.patch.object(trading, "time", clock):
                with self.assertRaises(TimeoutError):
                    trading.http_get_json("https://x.test/feed")

    def test_short_body_is_incomplete_read_not_a_parse_error(self):
        resp = FakeResponse([b'{"a": 1'],
                            {"Content-Length": "1000"})
        with mock.patch.object(https_ctx, "urlopen",
                               lambda req, timeout=None, **kw: resp):
            with self.assertRaises(http.client.IncompleteRead):
                trading.http_get_json("https://x.test/feed")


class PolymarketRetryCase(unittest.TestCase):
    def make_client(self, getter):
        self.farm = FakeFarm()
        self.wall = [NOW]
        self.calls = []

        def counting(url):
            self.calls.append(url)
            return getter(url)

        self.client = pm.PolymarketClient(
            self.farm, getter=counting, clock=lambda: self.wall[0],
            sleeper=lambda n: self.wall.__setitem__(
                0, self.wall[0] + n))
        return self.client

    def outcomes(self):
        return [r["outcome"] for r in self.farm.q(
            "SELECT outcome FROM polymarket_requests ORDER BY id")]

    def test_transient_reset_retried_then_succeeds(self):
        state = {"fail": True}

        def getter(url):
            if state["fail"]:
                state["fail"] = False
                raise urllib.error.URLError(
                    ConnectionResetError(104,
                                         "Connection reset by peer"))
            return []

        client = self.make_client(getter)
        self.assertEqual(client.get(GAMMA_PAGE), [])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.outcomes(), ["error", "ok"])

    def test_incomplete_read_retried(self):
        state = {"fail": True}

        def getter(url):
            if state["fail"]:
                state["fail"] = False
                raise http.client.IncompleteRead(b"partial", 10)
            return {"markets": []}

        client = self.make_client(getter)
        self.assertEqual(client.get(GAMMA_PAGE), {"markets": []})
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.outcomes(), ["error", "ok"])

    def test_persistent_transient_failure_is_bounded(self):
        def getter(url):
            raise urllib.error.URLError("timed out")

        client = self.make_client(getter)
        with self.assertRaises(PublicDataError) as c:
            client.get(GAMMA_PAGE)
        self.assertFalse(c.exception.rate_limited)
        self.assertFalse(c.exception.budget)
        self.assertEqual(len(self.calls), pm.GET_ATTEMPTS)

    def test_429_never_retried(self):
        def getter(url):
            raise urllib.error.HTTPError(url, 429, "no", {}, None)

        client = self.make_client(getter)
        with self.assertRaises(PublicDataError) as c:
            client.get(GAMMA_PAGE)
        self.assertTrue(c.exception.rate_limited)
        self.assertEqual(len(self.calls), 1)

    def test_deadline_refusal_not_retried(self):
        client = self.make_client(lambda url: [])
        with self.assertRaises(PublicDataError) as c:
            client.get(GAMMA_PAGE, deadline_ts=NOW + 0.5)
        self.assertTrue(c.exception.budget)
        self.assertEqual(len(self.calls), 0)


if __name__ == "__main__":
    unittest.main()
