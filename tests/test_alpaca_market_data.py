import unittest
from decimal import Decimal

import httpx

from swing_trading_assistant.providers import AlpacaMarketDataClient, AlpacaMarketDataError


class AlpacaMarketDataTest(unittest.TestCase):
    def test_reads_valid_realtime_snapshot_from_official_host(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "symbol": "AAPL",
                    "latestQuote": {
                        "bp": 201.10,
                        "ap": 201.12,
                        "t": "2026-09-01T17:00:00.100Z",
                        "c": ["R"],
                    },
                    "latestTrade": {
                        "p": 201.11,
                        "t": "2026-09-01T17:00:00.200Z",
                        "c": ["@"],
                    },
                },
            )

        client = AlpacaMarketDataClient(
            "unused", "unused", feed="iex", transport=httpx.MockTransport(handler)
        )
        try:
            snapshot = client.activation_snapshot("aapl")
        finally:
            client.close()

        self.assertEqual(snapshot.symbol, "AAPL")
        self.assertEqual(snapshot.bid, Decimal("201.1"))
        self.assertEqual(snapshot.ask, Decimal("201.12"))
        self.assertEqual(snapshot.last_trade, Decimal("201.11"))
        self.assertEqual(snapshot.feed, "iex")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(seen[0].url.host, "data.alpaca.markets")
        self.assertEqual(seen[0].url.path, "/v2/stocks/AAPL/snapshot")
        self.assertEqual(seen[0].url.params["feed"], "iex")

    def test_rejects_unofficial_host_delayed_feed_and_invalid_symbol(self) -> None:
        with self.assertRaisesRegex(ValueError, "official"):
            AlpacaMarketDataClient("unused", "unused", "https://example.invalid")
        with self.assertRaisesRegex(ValueError, "real-time"):
            AlpacaMarketDataClient("unused", "unused", feed="delayed_sip")

        client = AlpacaMarketDataClient(
            "unused",
            "unused",
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        )
        try:
            with self.assertRaisesRegex(ValueError, "symbol"):
                client.activation_snapshot("../../account")
        finally:
            client.close()

    def test_rejects_incomplete_nonfinite_or_locked_snapshot(self) -> None:
        payloads = (
            {},
            {
                "latestQuote": {"bp": 10, "ap": 10, "t": "2026-09-01T17:00:00Z"},
                "latestTrade": {"p": 10, "t": "2026-09-01T17:00:00Z"},
            },
            {
                "latestQuote": {"bp": 10, "ap": 11, "t": "2026-09-01T17:00:00Z"},
                "latestTrade": {"p": "NaN", "t": "2026-09-01T17:00:00Z"},
            },
            {
                "latestQuote": {"bp": 10, "ap": 11, "t": "not-a-time"},
                "latestTrade": {"p": 10.5, "t": "2026-09-01T17:00:00Z"},
            },
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                client = AlpacaMarketDataClient(
                    "unused",
                    "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaises(ValueError):
                        client.activation_snapshot("AAPL")
                finally:
                    client.close()

    def test_provider_failures_are_redacted(self) -> None:
        secret_body = "provider-secret-body"
        client = AlpacaMarketDataClient(
            "fake-key",
            "fake-secret",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(401, text=secret_body)
            ),
        )
        try:
            with self.assertRaises(AlpacaMarketDataError) as raised:
                client.activation_snapshot("AAPL")
        finally:
            client.close()
        self.assertNotIn(secret_body, str(raised.exception))
        self.assertNotIn("fake-secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
