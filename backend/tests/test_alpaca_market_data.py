import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from swing_trading_assistant.providers import AlpacaMarketDataClient, AlpacaMarketDataError


class AlpacaMarketDataTest(unittest.TestCase):
    def test_exit_snapshot_preserves_independent_optional_trade_and_source_clocks(self) -> None:
        quote_at = datetime(2026, 9, 1, 17, tzinfo=UTC)
        for age in (None, 8, 24, 120, -1):
            with self.subTest(age=age):
                payload = {
                    "latestQuote": {"bp": 100, "ap": 101, "t": quote_at.isoformat()},
                    "latestTrade": None if age is None else {
                        "p": 100.5,
                        "t": (quote_at - timedelta(seconds=age)).isoformat(),
                        "c": ["@"],
                    },
                }
                seen = []

                def handler(request: httpx.Request, seen=seen, payload=payload) -> httpx.Response:
                    seen.append(request)
                    return httpx.Response(200, json=payload)

                client = AlpacaMarketDataClient(
                    "unused", "unused", transport=httpx.MockTransport(handler)
                )
                try:
                    result = client.exit_snapshot("aapl")
                    self.assertEqual(len(seen), 1)
                    self.assertEqual(result.quote_at, quote_at)
                    self.assertEqual(result.trade_at, None if age is None else
                                     quote_at - timedelta(seconds=age))
                    self.assertEqual(result.last_trade, None if age is None else Decimal("100.5"))
                    if age is None:
                        self.assertEqual(result.trade_conditions, ())
                        with self.assertRaises(ValueError):
                            client.activation_snapshot("AAPL")
                finally:
                    client.close()

    def test_exit_snapshot_rejects_invalid_quote_and_malformed_present_trade(self) -> None:
        valid_quote = {"bp": 100, "ap": 101, "t": "2026-09-01T17:00:00Z"}
        for quote, trade in (
            (None, None),
            ({**valid_quote, "bp": "NaN"}, None),
            ({**valid_quote, "ap": 100}, None),
            ({**valid_quote, "t": "2026-09-01T17:00:00"}, None),
            (valid_quote, {}),
            (valid_quote, {"p": 100, "t": "not-a-time"}),
        ):
            with self.subTest(quote=quote, trade=trade):
                client = AlpacaMarketDataClient(
                    "unused", "unused", transport=httpx.MockTransport(
                        lambda request, quote=quote, trade=trade: httpx.Response(200, json={
                            "latestQuote": quote, "latestTrade": trade,
                        })
                    ),
                )
                try:
                    with self.assertRaises(ValueError):
                        client.exit_snapshot("AAPL")
                finally:
                    client.close()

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
            "unused", "unused", feed="sip", transport=httpx.MockTransport(handler)
        )
        try:
            snapshot = client.activation_snapshot("aapl")
        finally:
            client.close()

        self.assertEqual(snapshot.symbol, "AAPL")
        self.assertEqual(snapshot.bid, Decimal("201.1"))
        self.assertEqual(snapshot.ask, Decimal("201.12"))
        self.assertEqual(snapshot.last_trade, Decimal("201.11"))
        self.assertEqual(snapshot.feed, "sip")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(seen[0].url.host, "data.alpaca.markets")
        self.assertEqual(seen[0].url.path, "/v2/stocks/AAPL/snapshot")
        self.assertEqual(seen[0].url.params["feed"], "sip")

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

    def test_reads_complete_batch_in_one_request_and_rejects_partial_response(self) -> None:
        seen: list[httpx.Request] = []

        def item(symbol: str, price: int) -> dict[str, object]:
            return {
                "symbol": symbol,
                "latestQuote": {
                    "bp": price,
                    "ap": price + 1,
                    "t": "2026-09-01T17:00:00.100Z",
                },
                "latestTrade": {
                    "p": price,
                    "t": "2026-09-01T17:00:00.200Z",
                },
            }

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"AAPL": item("AAPL", 100), "MSFT": item("MSFT", 200)})

        client = AlpacaMarketDataClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            snapshots = client.activation_snapshots(("aapl", "MSFT"))
        finally:
            client.close()

        self.assertEqual(set(snapshots), {"AAPL", "MSFT"})
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].url.path, "/v2/stocks/snapshots")
        self.assertEqual(seen[0].url.params["symbols"], "AAPL,MSFT")

        partial = AlpacaMarketDataClient(
            "unused",
            "unused",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"AAPL": item("AAPL", 100)})
            ),
        )
        try:
            with self.assertRaisesRegex(AlpacaMarketDataError, "incomplete"):
                partial.activation_snapshots(("AAPL", "MSFT"))
        finally:
            partial.close()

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

    def test_reads_complete_inclusive_interval_trades_with_pagination(self) -> None:
        start = datetime(2026, 9, 1, 17, 0, tzinfo=UTC)
        end = start + timedelta(seconds=30)
        seen: list[httpx.Request] = []

        def trade(symbol: str, trade_id: int, seconds: int) -> dict[str, object]:
            return {
                "i": trade_id,
                "x": "V",
                "p": 100 + trade_id,
                "s": 10,
                "t": (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z"),
                "c": ["@"],
                "z": "C",
            }

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.params.get("page_token") is None:
                return httpx.Response(
                    200,
                    json={
                        "trades": {"AAPL": [trade("AAPL", 1, 0)]},
                        "next_page_token": "next-token",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "trades": {"MSFT": [trade("MSFT", 2, 30)]},
                    "next_page_token": None,
                },
            )

        client = AlpacaMarketDataClient(
            "unused", "unused", feed="iex", transport=httpx.MockTransport(handler)
        )
        try:
            result = client.interval_trades(("AAPL", "MSFT"), start=start, end=end)
        finally:
            client.close()

        self.assertTrue(result.complete)
        self.assertEqual(result.page_count, 2)
        self.assertEqual(len(result.page_hashes), 2)
        self.assertTrue(all(len(value) == 64 for value in result.page_hashes))
        self.assertEqual(result.trades["AAPL"][0].trade_at, start)
        self.assertEqual(result.trades["MSFT"][0].trade_at, end)
        self.assertEqual(len(result.source_hash), 64)
        self.assertEqual(seen[0].url.path, "/v2/stocks/trades")
        self.assertEqual(seen[0].url.params["feed"], "iex")
        self.assertEqual(seen[0].url.params["start"], "2026-09-01T17:00:00Z")
        self.assertEqual(seen[0].url.params["end"], "2026-09-01T17:00:30Z")
        self.assertEqual(seen[1].url.params["page_token"], "next-token")

    def test_interval_trades_rejects_ambiguous_or_out_of_window_pages(self) -> None:
        start = datetime(2026, 9, 1, 17, 0, tzinfo=UTC)
        end = start + timedelta(seconds=30)
        invalid_payloads = (
            {"trades": {}, "next_page_token": "same"},
            {
                "trades": {
                    "AAPL": [
                        {
                            "i": 1,
                            "x": "V",
                            "p": 100,
                            "s": 10,
                            "t": "2026-09-01T17:00:31Z",
                            "c": [],
                            "z": "C",
                        }
                    ]
                },
                "next_page_token": None,
            },
        )
        for payload in invalid_payloads:
            calls = 0

            def handler(request: httpx.Request, payload=payload) -> httpx.Response:  # type: ignore[no-untyped-def]
                nonlocal calls
                calls += 1
                if payload.get("next_page_token") == "same" and calls > 1:
                    return httpx.Response(200, json=payload)
                return httpx.Response(200, json=payload)

            client = AlpacaMarketDataClient(
                "unused", "unused", transport=httpx.MockTransport(handler)
            )
            try:
                with self.assertRaises(AlpacaMarketDataError):
                    client.interval_trades(("AAPL",), start=start, end=end)
            finally:
                client.close()

    def test_reads_complete_inclusive_interval_quotes_with_pagination(self) -> None:
        start = datetime(2026, 9, 1, 17, 0, tzinfo=UTC)
        end = start + timedelta(seconds=30)
        seen: list[httpx.Request] = []

        def quote(*, seconds: int, bid: int, ask: int) -> dict[str, object]:
            return {
                "ax": "V",
                "ap": ask,
                "as": 2,
                "bx": "V",
                "bp": bid,
                "bs": 3,
                "t": (start + timedelta(seconds=seconds))
                .isoformat()
                .replace("+00:00", "Z"),
                "c": ["R"],
                "z": "C",
            }

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.params.get("page_token") is None:
                return httpx.Response(
                    200,
                    json={
                        "quotes": {"AAPL": [quote(seconds=0, bid=99, ask=100)]},
                        "next_page_token": "next-token",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "quotes": {"MSFT": [quote(seconds=30, bid=199, ask=200)]},
                    "next_page_token": None,
                },
            )

        client = AlpacaMarketDataClient(
            "unused", "unused", feed="iex", transport=httpx.MockTransport(handler)
        )
        try:
            result = client.interval_quotes(("AAPL", "MSFT"), start=start, end=end)
        finally:
            client.close()

        self.assertTrue(result.complete)
        self.assertEqual(result.page_count, 2)
        self.assertEqual(len(result.page_hashes), 2)
        self.assertTrue(all(len(value) == 64 for value in result.page_hashes))
        self.assertEqual(result.quotes["AAPL"][0].ask, Decimal("100"))
        self.assertEqual(result.quotes["MSFT"][0].quote_at, end)
        self.assertEqual(len(result.source_hash), 64)
        self.assertEqual(seen[0].url.path, "/v2/stocks/quotes")
        self.assertEqual(seen[0].url.params["feed"], "iex")
        self.assertEqual(seen[0].url.params["start"], "2026-09-01T17:00:00Z")
        self.assertEqual(seen[0].url.params["end"], "2026-09-01T17:00:30Z")
        self.assertEqual(seen[1].url.params["page_token"], "next-token")

    def test_interval_quotes_rejects_ambiguous_or_out_of_window_pages(self) -> None:
        start = datetime(2026, 9, 1, 17, 0, tzinfo=UTC)
        end = start + timedelta(seconds=30)
        valid = {
            "ax": "V",
            "ap": 101,
            "as": 2,
            "bx": "V",
            "bp": 100,
            "bs": 3,
            "t": "2026-09-01T17:00:31Z",
            "c": [],
            "z": "C",
        }
        invalid_payloads = (
            {"quotes": {}, "next_page_token": "same"},
            {"quotes": {"AAPL": [valid]}, "next_page_token": None},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                client = AlpacaMarketDataClient(
                    "unused",
                    "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaises(AlpacaMarketDataError):
                        client.interval_quotes(("AAPL",), start=start, end=end)
                finally:
                    client.close()

    def test_provider_failures_are_redacted(self) -> None:
        secret_body = "provider-secret-body"
        client = AlpacaMarketDataClient(
            "fake-key",
            "fake-secret",
            transport=httpx.MockTransport(lambda request: httpx.Response(401, text=secret_body)),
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
