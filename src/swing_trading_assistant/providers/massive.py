"""Read-only Massive REST adapter for adjusted daily aggregate bars."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any

import httpx


class MassiveError(RuntimeError):
    pass


class MassiveTickerType(StrEnum):
    COMMON_STOCK = "CS"
    ETF = "ETF"


class MassiveCorporateEventStatus(StrEnum):
    APPROVED = "approved"
    CANCELED = "canceled"
    CONFIRMED = "confirmed"
    HISTORICAL = "historical"
    PENDING_APPROVAL = "pending_approval"
    POSTPONED = "postponed"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True, slots=True)
class MassiveDailyBarsResponse:
    symbol: str
    status: str
    results: tuple[dict[str, Any], ...]
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class MassiveFullMarketSnapshotResponse:
    status: str
    results: tuple[dict[str, Any], ...]
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class MassiveTickerReferenceResponse:
    symbol: str
    status: str
    result: dict[str, Any]
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class MassiveTickerProfile:
    symbol: str
    ticker_type: MassiveTickerType
    active: bool
    market: str
    locale: str
    currency: str


@dataclass(frozen=True, slots=True)
class MassiveCorporateEvent:
    symbol: str
    event_date: date
    event_type: str
    status: MassiveCorporateEventStatus


class MassiveClient:
    _RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.massive.com",
        *,
        transport: httpx.BaseTransport | None = None,
        max_attempts: int = 4,
        retry_delay_cap_seconds: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if base_url.rstrip("/") != "https://api.massive.com":
            raise ValueError("MassiveClient only permits the official API endpoint.")
        if not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10.")
        if not 0 <= retry_delay_cap_seconds <= 300:
            raise ValueError("retry_delay_cap_seconds must be between 0 and 300.")
        self._client = httpx.Client(
            base_url="https://api.massive.com",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            transport=transport,
        )
        self._max_attempts = max_attempts
        self._retry_delay_cap_seconds = retry_delay_cap_seconds
        self._sleep = sleep
        self._now = now or (lambda: datetime.now(UTC))

    def close(self) -> None:
        self._client.close()

    def daily_bars(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        return list(self.daily_bars_response(symbol, start, end).results)

    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse:
        normalized = symbol.strip().upper()
        response = self._get(
            f"/v2/aggs/ticker/{normalized}/range/1/day/{start.isoformat()}/{end.isoformat()}",
            params={"adjusted": "true", "sort": "asc", "limit": 50000},
            operation="daily-bars",
        )
        if response.is_error:
            raise MassiveError(
                f"Massive daily-bars request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
        except (ValueError, UnicodeError):
            raise MassiveError("Massive daily-bars response is invalid.") from None
        if not isinstance(payload, dict):
            raise MassiveError("Massive daily-bars response is invalid.")
        if payload.get("status") not in {"OK", "DELAYED"}:
            raise MassiveError("Massive daily-bars response status is invalid.")
        results = payload.get("results", [])
        if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
            raise MassiveError("Massive results must be an array of objects.")
        return MassiveDailyBarsResponse(
            symbol=normalized,
            status=str(payload["status"]),
            results=tuple(results),
            raw_payload=dict(payload),
        )

    def full_market_snapshot(self) -> MassiveFullMarketSnapshotResponse:
        """Read one non-OTC U.S. stock snapshot page for discovery only."""
        response = self._get(
            "/v2/snapshot/locale/us/markets/stocks/tickers",
            params={"include_otc": "false"},
            operation="full-market-snapshot",
            timeout=httpx.Timeout(60.0, connect=5.0),
        )
        if response.is_error:
            raise MassiveError(
                "Massive full-market-snapshot request failed with HTTP "
                f"{response.status_code}."
            )
        try:
            payload = response.json()
            results = payload["tickers"]
            count = payload.get("count")
            if (
                payload["status"] not in {"OK", "DELAYED"}
                or not isinstance(results, list)
                or not all(isinstance(item, dict) for item in results)
                or payload.get("next_url")
                or (count is not None and (not isinstance(count, int) or count != len(results)))
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise MassiveError(
                "Massive full-market-snapshot response is incomplete or invalid."
            ) from None
        return MassiveFullMarketSnapshotResponse(
            status=str(payload["status"]),
            results=tuple(results),
            raw_payload=dict(payload),
        )

    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile:
        """Read and validate the asset classification used by the event gate."""
        response = self.ticker_reference_response(symbol, as_of=as_of)
        result = response.result
        normalized = response.symbol
        try:
            profile = MassiveTickerProfile(
                symbol=str(result["ticker"]).strip().upper(),
                ticker_type=MassiveTickerType(str(result["type"]).strip().upper()),
                active=result["active"],
                market=str(result["market"]).strip().lower(),
                locale=str(result["locale"]).strip().lower(),
                currency=str(result["currency_name"]).strip().upper(),
            )
        except (KeyError, TypeError, ValueError):
            raise MassiveError("Massive ticker-profile response is invalid.") from None
        if (
            profile.symbol != normalized
            or not isinstance(profile.active, bool)
            or not profile.active
            or profile.market != "stocks"
            or profile.locale != "us"
            or profile.currency != "USD"
        ):
            raise MassiveError("Massive ticker-profile response is ineligible.")
        return profile

    def ticker_reference_response(
        self, symbol: str, *, as_of: date
    ) -> MassiveTickerReferenceResponse:
        """Read attributable reference data without deciding universe eligibility."""
        normalized = symbol.strip().upper()
        if not normalized or len(normalized) > 15 or not all(
            character.isalnum() or character in {".", "-"} for character in normalized
        ):
            raise ValueError("symbol is invalid.")
        response = self._get(
            f"/v3/reference/tickers/{normalized}",
            params={"date": as_of.isoformat()},
            operation="ticker-profile",
        )
        if response.is_error:
            raise MassiveError(
                f"Massive ticker-profile request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
            result = payload["results"]
            if (
                payload["status"] != "OK"
                or not isinstance(result, dict)
                or str(result.get("ticker", "")).strip().upper() != normalized
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise MassiveError("Massive ticker-profile response is invalid.") from None
        return MassiveTickerReferenceResponse(
            symbol=normalized,
            status="OK",
            result=dict(result),
            raw_payload=dict(payload),
        )

    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[MassiveCorporateEvent, ...]:
        """Read one complete TMX earnings-event page for a bounded symbol window."""
        normalized = symbol.strip().upper()
        if not normalized or start > end:
            raise ValueError("A valid symbol and ordered event date window are required.")
        response = self._get(
            "/tmx/v1/corporate-events",
            params={
                "ticker": normalized,
                "date.gte": start.isoformat(),
                "date.lte": end.isoformat(),
                "type": (
                    "earnings_announcement_date,earnings_results_announcement,"
                    "earnings_conference_call"
                ),
                "limit": 50000,
                "sort": "date.asc",
            },
            operation="earnings-calendar",
        )
        if response.is_error:
            raise MassiveError(
                f"Massive earnings-calendar request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
            results = payload["results"]
            if (
                payload["status"] != "OK"
                or not isinstance(results, list)
                or not all(isinstance(item, dict) for item in results)
                or payload.get("next_url")
            ):
                raise ValueError
            events = tuple(_parse_corporate_event(item) for item in results)
        except (KeyError, TypeError, ValueError):
            raise MassiveError(
                "Massive earnings-calendar response is incomplete or invalid."
            ) from None
        if any(
            event.symbol != normalized or not start <= event.event_date <= end
            for event in events
        ):
            raise MassiveError("Massive earnings-calendar response identity is invalid.")
        return events

    def _get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int],
        operation: str,
        timeout: httpx.Timeout | None = None,
    ) -> httpx.Response:
        """Retry only idempotent provider reads with a strict attempt/delay bound."""
        for attempt in range(1, self._max_attempts + 1):
            try:
                if timeout is None:
                    response = self._client.get(path, params=params)
                else:
                    response = self._client.get(path, params=params, timeout=timeout)
            except httpx.RequestError:
                if attempt == self._max_attempts:
                    raise MassiveError(f"Massive {operation} request failed.") from None
                self._sleep(self._retry_delay(None, attempt))
                continue
            if response.status_code not in self._RETRYABLE_STATUS_CODES:
                return response
            if attempt == self._max_attempts:
                return response
            self._sleep(self._retry_delay(response.headers.get("Retry-After"), attempt))
        raise AssertionError("Massive GET retry loop exhausted unexpectedly.")

    def _retry_delay(self, retry_after: str | None, attempt: int) -> float:
        fallback = min(float(2 ** (attempt - 1)), self._retry_delay_cap_seconds)
        if retry_after is None:
            return fallback
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                seconds = (retry_at - self._now()).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return fallback
        return min(max(seconds, 0.0), self._retry_delay_cap_seconds)


def _parse_corporate_event(payload: dict[str, Any]) -> MassiveCorporateEvent:
    event_types = {
        "earnings_announcement_date",
        "earnings_results_announcement",
        "earnings_conference_call",
    }
    symbol = str(payload["ticker"]).strip().upper()
    event_type = str(payload["type"]).strip().lower()
    if not symbol or event_type not in event_types:
        raise ValueError("unsupported corporate event")
    return MassiveCorporateEvent(
        symbol=symbol,
        event_date=date.fromisoformat(str(payload["date"])),
        event_type=event_type,
        status=MassiveCorporateEventStatus(str(payload["status"]).strip().lower()),
    )
