import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx

from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
from swing_trading_assistant.providers import (
    MassiveClient,
    MassiveError,
    MassiveTickerType,
)


class ProviderBoundaryTest(unittest.TestCase):
    def test_massive_retries_rate_limits_using_bounded_retry_after(self) -> None:
        attempts = 0
        delays: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return httpx.Response(429, headers={"Retry-After": "90"})
            return httpx.Response(200, json={"status": "OK", "results": []})

        client = MassiveClient(
            "unused",
            transport=httpx.MockTransport(handler),
            max_attempts=3,
            retry_delay_cap_seconds=5,
            sleep=delays.append,
        )
        try:
            client.daily_bars("SPY", date(2025, 1, 1), date(2025, 1, 2))
        finally:
            client.close()
        self.assertEqual(attempts, 3)
        self.assertEqual(delays, [5.0, 5.0])

    def test_massive_retries_retry_after_http_date_and_transport_errors(self) -> None:
        attempts = 0
        delays: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("provider unavailable", request=request)
            if attempts == 2:
                return httpx.Response(
                    503,
                    headers={"Retry-After": "Thu, 03 Sep 2026 20:00:07 GMT"},
                )
            return httpx.Response(200, json={"status": "OK", "results": []})

        client = MassiveClient(
            "unused",
            transport=httpx.MockTransport(handler),
            max_attempts=3,
            sleep=delays.append,
            now=lambda: datetime(2026, 9, 3, 20, tzinfo=UTC),
        )
        try:
            client.daily_bars("SPY", date(2025, 1, 1), date(2025, 1, 2))
        finally:
            client.close()
        self.assertEqual(attempts, 3)
        self.assertEqual(delays, [1.0, 7.0])

    def test_massive_does_not_retry_nontransient_client_errors(self) -> None:
        attempts = 0
        delays: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(401, json={"secret": "must-not-appear"})

        client = MassiveClient(
            "unused",
            transport=httpx.MockTransport(handler),
            sleep=delays.append,
        )
        try:
            with self.assertRaisesRegex(MassiveError, "HTTP 401") as raised:
                client.daily_bars("SPY", date(2025, 1, 1), date(2025, 1, 2))
        finally:
            client.close()
        self.assertEqual(attempts, 1)
        self.assertEqual(delays, [])
        self.assertNotIn("must-not-appear", str(raised.exception))

    def test_massive_uses_only_official_endpoint_and_read_only_get(self) -> None:
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, str(request.url)))
            self.assertIn("Authorization", request.headers)
            return httpx.Response(200, json={"status": "OK", "results": []})

        client = MassiveClient("unused", transport=httpx.MockTransport(handler))
        try:
            client.daily_bars("SPY", date(2025, 1, 1), date(2025, 1, 2))
        finally:
            client.close()
        self.assertEqual(seen[0][0], "GET")
        self.assertTrue(seen[0][1].startswith("https://api.massive.com/"))
        with self.assertRaisesRegex(ValueError, "official"):
            MassiveClient("unused", "https://example.invalid")

    def test_massive_full_market_snapshot_is_complete_read_only_and_non_otc(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "DELAYED",
                    "count": 1,
                    "tickers": [{"ticker": "JPM", "day": {"c": 200, "v": 1000}}],
                },
            )

        client = MassiveClient("unused", transport=httpx.MockTransport(handler))
        try:
            snapshot = client.full_market_snapshot()
        finally:
            client.close()
        self.assertEqual(snapshot.status, "DELAYED")
        self.assertEqual(snapshot.results[0]["ticker"], "JPM")
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(
            seen[0].url.path, "/v2/snapshot/locale/us/markets/stocks/tickers"
        )
        self.assertEqual(seen[0].url.params["include_otc"], "false")

    def test_massive_full_market_snapshot_rejects_partial_or_malformed_pages(self) -> None:
        for payload in (
            {"status": "OK", "count": 2, "tickers": [{"ticker": "JPM"}]},
            {
                "status": "OK",
                "count": 1,
                "tickers": [{"ticker": "JPM"}],
                "next_url": "secret-next-page",
            },
        ):
            client = MassiveClient(
                "unused",
                transport=httpx.MockTransport(
                    lambda request, payload=payload: httpx.Response(200, json=payload)
                ),
            )
            try:
                with self.assertRaises(MassiveError) as raised:
                    client.full_market_snapshot()
            finally:
                client.close()
            self.assertNotIn("secret-next-page", str(raised.exception))

    def test_massive_reads_typed_unadjusted_consolidated_minute_envelope(self) -> None:
        start = datetime(2026, 9, 4, 15, 30, 15, tzinfo=UTC)
        end = start + timedelta(minutes=2)
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "DELAYED",
                    "resultsCount": 2,
                    "results": [
                        {
                            "t": 1788535800000,
                            "o": 101,
                            "h": 103,
                            "l": 99,
                            "c": 102,
                            "v": 200,
                            "vw": 101.5,
                            "n": 20,
                        },
                        {
                            "t": 1788535860000,
                            "o": 102,
                            "h": 104,
                            "l": 100,
                            "c": 103,
                            "v": 210,
                            "vw": 102.5,
                            "n": 21,
                        },
                    ],
                },
            )

        client = MassiveClient("unused", transport=httpx.MockTransport(handler))
        try:
            response = client.minute_bars_response("amzn", start=start, end=end)
        finally:
            client.close()

        self.assertEqual(response.symbol, "AMZN")
        self.assertEqual(response.status, "DELAYED")
        self.assertTrue(response.transport_complete)
        self.assertEqual(response.bars[0].low, Decimal("99"))
        self.assertEqual(response.source_scope, "CONSOLIDATED_MINUTE_ENVELOPE_CONSERVATIVE")
        self.assertEqual(len(response.source_hash), 64)
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(
            seen[0].url.path,
            "/v2/aggs/ticker/AMZN/range/1/minute/1788535815000/1788535935000",
        )
        self.assertEqual(seen[0].url.params["adjusted"], "false")
        self.assertEqual(seen[0].url.params["sort"], "asc")

    def test_massive_minute_envelope_rejects_partial_or_malformed_response(self) -> None:
        start = datetime(2026, 9, 4, 15, 30, 15, tzinfo=UTC)
        end = start + timedelta(minutes=2)
        payloads = (
            {
                "status": "OK",
                "resultsCount": 0,
                "results": [],
                "next_url": "secret-page",
            },
            {
                "status": "OK",
                "resultsCount": 1,
                "results": [
                    {
                        "t": 1788535800001,
                        "o": 101,
                        "h": 103,
                        "l": 99,
                        "c": 102,
                        "v": 200,
                        "vw": 101.5,
                        "n": 20,
                    }
                ],
            },
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                client = MassiveClient(
                    "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaises(MassiveError) as raised:
                        client.minute_bars_response("AMZN", start=start, end=end)
                finally:
                    client.close()
                self.assertNotIn("secret-page", str(raised.exception))

    def test_alpaca_adapter_has_only_read_calls_on_paper_endpoint(self) -> None:
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, str(request.url)))
            if request.url.path == "/v2/calendar":
                return httpx.Response(200, json=[])
            if request.url.path == "/v2/clock":
                return httpx.Response(200, json={"is_open": False})
            return httpx.Response(
                200,
                json={
                    "id": "must-not-be-retained",
                    "account_number": "must-not-be-retained",
                    "status": "ACTIVE",
                    "currency": "USD",
                    "trading_blocked": False,
                    "account_blocked": False,
                    "trade_suspended_by_user": False,
                    "cash": "1000.00",
                    "equity": "1000.00",
                    "non_marginable_buying_power": "1000.00",
                },
            )

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            account = client.account()
            client.clock()
            client.calendar(date(2025, 1, 1), date(2025, 1, 2))
        finally:
            client.close()
        self.assertEqual({method for method, _ in seen}, {"GET"})
        self.assertTrue(
            all(url.startswith("https://paper-api.alpaca.markets/") for _, url in seen)
        )
        self.assertFalse(any("/orders" in url for _, url in seen))
        self.assertNotIn("must-not-be-retained", repr(account))
        with self.assertRaisesRegex(ValueError, "Paper endpoint"):
            AlpacaPaperClient("unused", "unused", "https://api.alpaca.markets")

    def test_massive_ticker_profile_strictly_classifies_etf(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": {
                        "ticker": "QQQ",
                        "type": "ETF",
                        "active": True,
                        "market": "stocks",
                        "locale": "us",
                        "currency_name": "usd",
                    },
                },
            )

        client = MassiveClient("unused", transport=httpx.MockTransport(handler))
        try:
            profile = client.ticker_profile("qqq", as_of=date(2026, 9, 2))
        finally:
            client.close()
        self.assertIs(profile.ticker_type, MassiveTickerType.ETF)
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(seen[0].url.path, "/v3/reference/tickers/QQQ")
        self.assertEqual(seen[0].url.params["date"], "2026-09-02")

    def test_massive_ticker_reference_preserves_attributable_raw_response(self) -> None:
        payload = {
            "status": "OK",
            "request_id": "provider-lineage",
            "results": {
                "ticker": "AAPL",
                "type": "CS",
                "active": True,
                "market": "stocks",
                "locale": "us",
                "currency_name": "usd",
            },
        }
        client = MassiveClient(
            "unused",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=payload)
            ),
        )
        try:
            response = client.ticker_reference_response(
                "aapl", as_of=date(2026, 9, 2)
            )
        finally:
            client.close()
        self.assertEqual(response.symbol, "AAPL")
        self.assertEqual(response.result["type"], "CS")
        self.assertEqual(response.raw_payload["request_id"], "provider-lineage")

    def test_massive_ticker_profile_fails_closed_without_echoing_payload(self) -> None:
        client = MassiveClient(
            "unused",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={"status": "OK", "results": {"ticker": "secret-value"}},
                )
            ),
        )
        try:
            with self.assertRaises(MassiveError) as raised:
                client.ticker_profile("AAPL", as_of=date(2026, 9, 2))
        finally:
            client.close()
        self.assertNotIn("secret-value", str(raised.exception))
