from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from swing_trading_assistant.providers import (
    AlphaVantageEarningsCalendarCache,
    AlphaVantageEarningsClient,
    AlphaVantageError,
)


def test_complete_calendar_is_fetched_once_and_filtered_locally() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            text=(
                "symbol,name,reportDate,fiscalDateEnding,estimate,currency\n"
                "AMZN,Amazon,2026-09-09,2026-06-30,1.0,USD\n"
                "MSFT,Microsoft,2026-10-20,2026-09-30,2.0,USD\n"
            ),
        )

    client = AlphaVantageEarningsClient(
        "secret",
        transport=httpx.MockTransport(handler),
        now=lambda: datetime(2026, 9, 4, tzinfo=UTC),
    )
    try:
        amazon = client.earnings_events("amzn", start=date(2026, 9, 4), end=date(2026, 9, 12))
        microsoft = client.earnings_events("MSFT", start=date(2026, 9, 4), end=date(2026, 11, 1))
    finally:
        client.close()

    assert [event.report_date for event in amazon] == [date(2026, 9, 9)]
    assert [event.symbol for event in microsoft] == ["MSFT"]
    assert len(requests) == 1
    assert requests[0].url.params["function"] == "EARNINGS_CALENDAR"
    assert requests[0].url.params["horizon"] == "3month"


@pytest.mark.parametrize(
    "payload",
    [
        '{"Information":"rate limit"}',
        "name,reportDate\nAmazon,2026-09-09\n",
        "symbol,reportDate\nAMZN,not-a-date\n",
    ],
)
def test_invalid_or_rate_limited_response_fails_closed(payload: str) -> None:
    client = AlphaVantageEarningsClient(
        "secret",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=payload)),
    )
    with pytest.raises(AlphaVantageError):
        client.earnings_events("AMZN", start=date.today(), end=date.today() + timedelta(days=5))
    client.close()


def test_unofficial_host_is_rejected() -> None:
    with pytest.raises(ValueError, match="official API endpoint"):
        AlphaVantageEarningsClient("secret", "https://example.invalid")


def test_shared_cache_survives_client_recreation() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="symbol,reportDate\nAMZN,2026-09-09\n")

    cache = AlphaVantageEarningsCalendarCache()

    def now() -> datetime:
        return datetime(2026, 9, 4, tzinfo=UTC)

    for _ in range(2):
        client = AlphaVantageEarningsClient(
            "secret",
            transport=httpx.MockTransport(handler),
            now=now,
            cache=cache,
        )
        client.earnings_events("AMZN", start=date(2026, 9, 4), end=date(2026, 9, 12))
        client.close()

    assert calls == 1
