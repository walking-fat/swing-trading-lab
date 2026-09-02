"""Read-only Massive REST adapter for adjusted daily aggregate bars."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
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
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.massive.com",
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if base_url.rstrip("/") != "https://api.massive.com":
            raise ValueError("MassiveClient only permits the official API endpoint.")
        self._client = httpx.Client(
            base_url="https://api.massive.com",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def daily_bars(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        return list(self.daily_bars_response(symbol, start, end).results)

    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse:
        normalized = symbol.strip().upper()
        try:
            response = self._client.get(
                f"/v2/aggs/ticker/{normalized}/range/1/day/{start.isoformat()}/{end.isoformat()}",
                params={"adjusted": "true", "sort": "asc", "limit": 50000},
            )
        except httpx.HTTPError:
            raise MassiveError("Massive daily-bars request failed.") from None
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

    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile:
        """Read and validate the asset classification used by the event gate."""
        normalized = symbol.strip().upper()
        if not normalized or len(normalized) > 15 or not all(
            character.isalnum() or character in {".", "-"} for character in normalized
        ):
            raise ValueError("symbol is invalid.")
        try:
            response = self._client.get(
                f"/v3/reference/tickers/{normalized}", params={"date": as_of.isoformat()}
            )
        except httpx.HTTPError:
            raise MassiveError("Massive ticker-profile request failed.") from None
        if response.is_error:
            raise MassiveError(
                f"Massive ticker-profile request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
            result = payload["results"]
            if payload["status"] != "OK" or not isinstance(result, dict):
                raise ValueError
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

    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[MassiveCorporateEvent, ...]:
        """Read one complete TMX earnings-event page for a bounded symbol window."""
        normalized = symbol.strip().upper()
        if not normalized or start > end:
            raise ValueError("A valid symbol and ordered event date window are required.")
        try:
            response = self._client.get(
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
            )
        except httpx.HTTPError:
            raise MassiveError("Massive earnings-calendar request failed.") from None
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
