import unittest
from datetime import date

import httpx

from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
from swing_trading_assistant.providers import (
    MassiveClient,
    MassiveCorporateEventStatus,
    MassiveError,
    MassiveTickerType,
)


class ProviderBoundaryTest(unittest.TestCase):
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

    def test_massive_tmx_earnings_query_is_bounded_and_complete(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "ticker": "AAPL",
                            "date": "2026-09-08",
                            "type": "earnings_announcement_date",
                            "status": "confirmed",
                        }
                    ],
                },
            )

        client = MassiveClient("unused", transport=httpx.MockTransport(handler))
        try:
            events = client.earnings_events(
                "AAPL", start=date(2026, 9, 3), end=date(2026, 9, 10)
            )
        finally:
            client.close()
        self.assertEqual(events[0].status, MassiveCorporateEventStatus.CONFIRMED)
        self.assertEqual(seen[0].url.path, "/tmx/v1/corporate-events")
        self.assertEqual(seen[0].url.params["ticker"], "AAPL")
        self.assertEqual(seen[0].url.params["limit"], "50000")

    def test_massive_tmx_pagination_or_malformed_data_fails_closed(self) -> None:
        for payload in (
            {"status": "OK", "results": [], "next_url": "secret-next-page"},
            {
                "status": "OK",
                "results": [
                    {
                        "ticker": "AAPL",
                        "date": "not-a-date",
                        "type": "earnings_announcement_date",
                        "status": "confirmed",
                    }
                ],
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
                    client.earnings_events(
                        "AAPL", start=date(2026, 9, 3), end=date(2026, 9, 10)
                    )
            finally:
                client.close()
            self.assertNotIn("secret-next-page", str(raised.exception))
