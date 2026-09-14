"""Read-only Alpha Vantage earnings-calendar adapter with a bounded shared cache."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from threading import Lock

import httpx

from swing_trading_assistant import execution_diagnostics as diagnostics


class AlphaVantageError(RuntimeError):
    """Raised when the earnings calendar cannot be verified completely."""


@dataclass(frozen=True, slots=True)
class AlphaVantageEarningsEvent:
    symbol: str
    report_date: date


class AlphaVantageEarningsCalendarCache:
    """Process-local cache that survives short-lived provider client instances."""

    def __init__(self, ttl: timedelta = timedelta(hours=12)) -> None:
        if not timedelta(minutes=1) <= ttl <= timedelta(days=1):
            raise ValueError("Alpha Vantage calendar cache TTL is invalid.")
        self._ttl = ttl
        self._lock = Lock()
        self._value: tuple[datetime, tuple[AlphaVantageEarningsEvent, ...]] | None = None

    def get_or_load(
        self,
        now: datetime,
        loader: Callable[[], tuple[AlphaVantageEarningsEvent, ...]],
    ) -> tuple[AlphaVantageEarningsEvent, ...]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise AlphaVantageError("Alpha Vantage cache clock must be timezone-aware.")
        with self._lock:
            if self._value is not None:
                observed_at, events = self._value
                if timedelta(0) <= now - observed_at < self._ttl:
                    return events
            events = loader()
            self._value = (now, events)
            return events


class AlphaVantageEarningsClient:
    """Download the complete three-month calendar once and filter it locally."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://www.alphavantage.co",
        *,
        transport: httpx.BaseTransport | None = None,
        now: Callable[[], datetime] | None = None,
        cache: AlphaVantageEarningsCalendarCache | None = None,
    ) -> None:
        if base_url.rstrip("/") != "https://www.alphavantage.co":
            raise ValueError("AlphaVantageEarningsClient only permits the official API endpoint.")
        if not api_key.strip() or any(character in api_key for character in "\r\n"):
            raise ValueError("Alpha Vantage API key is invalid.")
        self._api_key = api_key
        self._client = httpx.Client(
            base_url="https://www.alphavantage.co",
            timeout=httpx.Timeout(30.0, connect=5.0),
            transport=transport,
        )
        self._now = now or (lambda: datetime.now(UTC))
        self._cache = cache or AlphaVantageEarningsCalendarCache()

    def close(self) -> None:
        self._client.close()

    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[AlphaVantageEarningsEvent, ...]:
        normalized = symbol.strip().upper()
        if not normalized or start > end:
            raise ValueError("A valid symbol and ordered event date window are required.")
        events = self._complete_calendar()
        return tuple(
            event
            for event in events
            if event.symbol == normalized and start <= event.report_date <= end
        )

    def _complete_calendar(self) -> tuple[AlphaVantageEarningsEvent, ...]:
        return self._cache.get_or_load(self._now(), self._fetch_calendar)

    def _fetch_calendar(self) -> tuple[AlphaVantageEarningsEvent, ...]:
        try:
            with diagnostics.request("alphavantage"):
                response = self._client.get(
                    "/query",
                    params={
                        "function": "EARNINGS_CALENDAR",
                        "horizon": "3month",
                        "apikey": self._api_key,
                    },
                )
        except httpx.RequestError:
            raise AlphaVantageError("Alpha Vantage earnings request failed.") from None
        if response.is_error:
            diagnostics.event(
                "HTTP_ERROR", http_status=response.status_code, provider="alphavantage")
            raise AlphaVantageError(
                f"Alpha Vantage earnings request failed with HTTP {response.status_code}."
            )
        return _parse_calendar(response.text)


@diagnostics.parsed_response
def _parse_calendar(payload: str) -> tuple[AlphaVantageEarningsEvent, ...]:
    stripped = payload.lstrip()
    if not stripped or stripped.startswith("{") or stripped.startswith("["):
        raise AlphaVantageError("Alpha Vantage earnings response is not a calendar CSV.")
    reader = csv.DictReader(io.StringIO(payload))
    if reader.fieldnames is None or not {"symbol", "reportDate"}.issubset(reader.fieldnames):
        raise AlphaVantageError("Alpha Vantage earnings response headers are incomplete.")
    parsed: list[AlphaVantageEarningsEvent] = []
    try:
        for row in reader:
            symbol = str(row["symbol"]).strip().upper()
            if not symbol:
                raise ValueError
            parsed.append(
                AlphaVantageEarningsEvent(
                    symbol=symbol,
                    report_date=date.fromisoformat(str(row["reportDate"]).strip()),
                )
            )
    except (KeyError, TypeError, ValueError):
        raise AlphaVantageError("Alpha Vantage earnings response contains invalid rows.") from None
    return tuple(parsed)
