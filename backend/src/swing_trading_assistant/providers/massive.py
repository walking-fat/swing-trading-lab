"""Read-only Massive REST adapter for adjusted daily aggregate bars."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any

import httpx

from swing_trading_assistant import execution_diagnostics as diagnostics


class MassiveError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class MassiveTickerProfileUnavailableEvidence:
    """Minimal failed-read facts, never a successful profile or eligibility finding."""

    symbol: str
    as_of: date
    observed_at: datetime
    provider: str = field(default="massive", init=False)
    endpoint: str = field(default="/v3/reference/tickers/{ticker}", init=False)
    operation: str = field(default="ticker-profile", init=False)
    http_status: int = field(default=404, init=False)

    def __post_init__(self) -> None:
        if (
            not _valid_reference_symbol(self.symbol)
            or type(self.as_of) is not date
            or self.observed_at.tzinfo is None
            or self.observed_at.utcoffset() is None
        ):
            raise ValueError("Ticker-profile unavailability identity is invalid.")


class MassiveTickerProfileUnavailable(MassiveError):
    """A confirmed 404 from the validated symbol/as-of reference request only."""

    def __init__(self, evidence: MassiveTickerProfileUnavailableEvidence) -> None:
        super().__init__("Massive ticker-profile request failed with HTTP 404.")
        self.evidence = evidence


class MassiveTickerType(StrEnum):
    COMMON_STOCK = "CS"
    ETF = "ETF"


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
class MassiveMinuteBar:
    started_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    vwap: Decimal
    transactions: int


@dataclass(frozen=True, slots=True)
class MassiveMinuteBarsResponse:
    """Transport-complete consolidated minute envelopes.

    Massive omits a minute when no eligible aggregate trade exists, so this
    type deliberately does not claim continuous tick-by-tick coverage.
    """

    symbol: str
    status: str
    requested_started_at: datetime
    requested_ended_at: datetime
    bars: tuple[MassiveMinuteBar, ...]
    source_scope: str
    response_hash: str
    source_hash: str
    transport_complete: bool = True


@dataclass(frozen=True, slots=True)
class MassiveReferencePages:
    """Every page of one paginated ``/v3/reference`` read (dividends or splits).

    ``complete`` is True only when the last page had no ``next_url``; a read that
    would need more than the page bound raises instead of returning a prefix."""

    symbol: str
    endpoint: str
    results: tuple[dict[str, Any], ...]
    raw_pages: tuple[dict[str, Any], ...]
    complete: bool = True


MAX_REFERENCE_PAGES = 20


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
        monotonic: Callable[[], float] = time.monotonic,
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
        self._monotonic = monotonic
        # HTTP attempts of this client, retries included (read by the split-lookup log).
        self.requests_made = 0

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
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive daily-bars response is invalid.") from None
        if not isinstance(payload, dict):
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive daily-bars response is invalid.")
        if payload.get("status") not in {"OK", "DELAYED"}:
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive daily-bars response status is invalid.")
        results = payload.get("results", [])
        if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive results must be an array of objects.")
        return MassiveDailyBarsResponse(
            symbol=normalized,
            status=str(payload["status"]),
            results=tuple(results),
            raw_payload=dict(payload),
        )

    def minute_bars_response(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
    ) -> MassiveMinuteBarsResponse:
        """Read one completely returned consolidated one-minute aggregate range."""
        normalized = symbol.strip().upper()
        started_at = _aware_utc(start, "start")
        ended_at = _aware_utc(end, "end")
        if (
            not normalized
            or len(normalized) > 15
            or not all(
                character.isalnum() or character in {".", "-"}
                for character in normalized
            )
            or started_at >= ended_at
            or ended_at - started_at > timedelta(days=1)
        ):
            raise ValueError("Massive minute-bar interval is invalid.")
        start_millis = int(started_at.timestamp() * 1000)
        end_millis = int(ended_at.timestamp() * 1000)
        response = self._get(
            f"/v2/aggs/ticker/{normalized}/range/1/minute/{start_millis}/{end_millis}",
            params={"adjusted": "false", "sort": "asc", "limit": 50000},
            operation="minute-bars",
        )
        if response.is_error:
            raise MassiveError(
                f"Massive minute-bars request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
            raw_results = payload.get("results", [])
            if (
                payload["status"] not in {"OK", "DELAYED"}
                or not isinstance(raw_results, list)
                or not all(isinstance(item, dict) for item in raw_results)
                or payload.get("next_url")
            ):
                raise ValueError
            result_count = payload.get("resultsCount")
            if result_count is not None and (
                type(result_count) is not int or result_count != len(raw_results)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive minute-bars response is incomplete or invalid.") from None
        bars = tuple(_minute_bar(item) for item in raw_results)
        if bars != tuple(sorted(bars, key=lambda item: item.started_at)) or len(
            {bar.started_at for bar in bars}
        ) != len(bars):
            raise MassiveError("Massive minute bars are overlapping or unordered.")
        lower_bound = started_at.replace(second=0, microsecond=0)
        upper_bound = ended_at.replace(second=0, microsecond=0)
        if any(not lower_bound <= bar.started_at <= upper_bound for bar in bars):
            raise MassiveError("Massive minute bar is outside the requested envelope.")
        source = {
            "schema_version": "massive-consolidated-minute-envelope-v1",
            "symbol": normalized,
            "status": str(payload["status"]),
            "requested_started_at": started_at,
            "requested_ended_at": ended_at,
            "source_scope": "CONSOLIDATED_MINUTE_ENVELOPE_CONSERVATIVE",
            "bars": [
                {
                    "started_at": bar.started_at,
                    "open": str(bar.open),
                    "high": str(bar.high),
                    "low": str(bar.low),
                    "close": str(bar.close),
                    "volume": str(bar.volume),
                    "vwap": str(bar.vwap),
                    "transactions": bar.transactions,
                }
                for bar in bars
            ],
            "transport_complete": True,
        }
        source_hash = hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        return MassiveMinuteBarsResponse(
            symbol=normalized,
            status=str(payload["status"]),
            requested_started_at=started_at,
            requested_ended_at=ended_at,
            bars=bars,
            source_scope="CONSOLIDATED_MINUTE_ENVELOPE_CONSERVATIVE",
            response_hash=hashlib.sha256(
                json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), default=str
                ).encode()
            ).hexdigest(),
            source_hash=source_hash,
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
            diagnostics.event("INVALID_RESPONSE", provider="massive")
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
            diagnostics.event("INVALID_RESPONSE", provider="massive")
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
        if not _valid_reference_symbol(normalized) or type(as_of) is not date:
            raise ValueError("Ticker-profile symbol or as-of date is invalid.")
        path = f"/v3/reference/tickers/{normalized}"
        response = self._get(
            path,
            params={"date": as_of.isoformat()},
            operation="ticker-profile",
        )
        if response.status_code == 404:
            request = response.request
            if (
                request.method != "GET"
                or request.url.scheme != "https"
                or request.url.host != "api.massive.com"
                or request.url.port not in {None, 443}
                or request.url.path != path
                or list(request.url.params.multi_items()) != [("date", as_of.isoformat())]
            ):
                raise MassiveError("Massive ticker-profile error identity is invalid.")
            raise MassiveTickerProfileUnavailable(
                MassiveTickerProfileUnavailableEvidence(
                    symbol=normalized,
                    as_of=as_of,
                    observed_at=_aware_utc(self._now(), "observed_at"),
                )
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
            diagnostics.event("INVALID_RESPONSE", provider="massive")
            raise MassiveError("Massive ticker-profile response is invalid.") from None
        return MassiveTickerReferenceResponse(
            symbol=normalized,
            status="OK",
            result=dict(result),
            raw_payload=dict(payload),
        )

    def reference_dividends(
        self, symbol: str, *, ex_date_gte: date, ex_date_lte: date
    ) -> MassiveReferencePages:
        """Every cash distribution with an ex-date in [gte, lte] (W-01a).

        ``cash_amount`` is the declared per-share amount (not split-adjusted)."""
        if type(ex_date_gte) is not date or type(ex_date_lte) is not date or (
            ex_date_gte > ex_date_lte
        ):
            raise ValueError("Dividend ex-date range is invalid.")
        return self._reference_pages(
            "/v3/reference/dividends", symbol, "dividends",
            {"ex_dividend_date.gte": ex_date_gte.isoformat(),
             "ex_dividend_date.lte": ex_date_lte.isoformat(),
             "order": "asc", "sort": "ex_dividend_date", "limit": 1000},
        )

    def reference_splits(
        self, symbol: str, *, max_seconds: float | None = None,
    ) -> MassiveReferencePages:
        """Every split on record for ``symbol`` (used to restate dividend amounts).

        ``max_seconds`` bounds the whole read: past it no further page or retry starts and
        the read raises ``MassiveError``; a request in flight still finishes."""
        return self._reference_pages(
            "/v3/reference/splits", symbol, "splits",
            {"order": "asc", "sort": "execution_date", "limit": 1000},
            give_up_at=None if max_seconds is None else self._monotonic() + max_seconds,
        )

    def _reference_pages(
        self, path: str, symbol: str, operation: str, params: Mapping[str, str | int],
        *, give_up_at: float | None = None,
    ) -> MassiveReferencePages:
        normalized = symbol.strip().upper()
        if not _valid_reference_symbol(normalized):
            raise ValueError("Reference symbol is invalid.")
        query: dict[str, str | int] = {"ticker": normalized, **params}
        results: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        for _ in range(MAX_REFERENCE_PAGES):
            if pages and give_up_at is not None and self._monotonic() > give_up_at:
                raise MassiveError(f"Massive {operation} read exceeded its time bound.")
            response = self._get(
                path, params=query, operation=operation, give_up_at=give_up_at)
            if response.is_error:
                raise MassiveError(
                    f"Massive {operation} request failed with HTTP {response.status_code}."
                )
            try:
                payload = response.json()
                page = payload.get("results", [])
                if (
                    payload["status"] != "OK"
                    or not isinstance(page, list)
                    or not all(isinstance(item, dict) for item in page)
                    or any(str(item.get("ticker", "")).upper() != normalized for item in page)
                ):
                    raise ValueError
            except (AttributeError, KeyError, TypeError, ValueError):
                diagnostics.event("INVALID_RESPONSE", provider="massive")
                raise MassiveError(f"Massive {operation} response is invalid.") from None
            pages.append(dict(payload))
            results.extend(page)
            next_url = payload.get("next_url")
            if not next_url:
                return MassiveReferencePages(normalized, path, tuple(results), tuple(pages))
            following = httpx.URL(str(next_url))
            cursor = following.params.get("cursor")
            if (
                following.scheme != "https"
                or following.host != "api.massive.com"
                or following.path != path
                or not cursor
            ):
                raise MassiveError(f"Massive {operation} pagination link is invalid.")
            query = {"cursor": cursor}
        raise MassiveError(f"Massive {operation} needs more than {MAX_REFERENCE_PAGES} pages.")

    def _get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int],
        operation: str,
        timeout: httpx.Timeout | None = None,
        give_up_at: float | None = None,
    ) -> httpx.Response:
        """Retry only idempotent provider reads with a strict attempt/delay bound.

        ``give_up_at`` (monotonic): no retry sleep that would end past it is started."""
        for attempt in range(1, self._max_attempts + 1):
            self.requests_made += 1
            try:
                with diagnostics.request("massive"):
                    if timeout is None:
                        response = self._client.get(path, params=params)
                    else:
                        response = self._client.get(path, params=params, timeout=timeout)
            except httpx.RequestError:
                if attempt == self._max_attempts:
                    raise MassiveError(f"Massive {operation} request failed.") from None
                self._sleep_before_retry(
                    self._retry_delay(None, attempt), operation, give_up_at)
                continue
            if response.is_error:
                diagnostics.event(
                    "HTTP_ERROR", http_status=response.status_code, provider="massive")
            if response.status_code not in self._RETRYABLE_STATUS_CODES:
                return response
            if attempt == self._max_attempts:
                return response
            self._sleep_before_retry(
                self._retry_delay(response.headers.get("Retry-After"), attempt),
                operation, give_up_at)
        raise AssertionError("Massive GET retry loop exhausted unexpectedly.")

    def _sleep_before_retry(
        self, delay: float, operation: str, give_up_at: float | None,
    ) -> None:
        if give_up_at is not None and self._monotonic() + delay > give_up_at:
            raise MassiveError(f"Massive {operation} read exceeded its time bound.") from None
        self._sleep(delay)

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


def _valid_reference_symbol(symbol: str) -> bool:
    return (
        1 <= len(symbol) <= 15
        and symbol.isascii()
        and symbol == symbol.upper()
        and symbol[0].isalnum()
        and all(character.isalnum() or character in {".", "-"} for character in symbol)
    )


def _aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def _positive_decimal(value: object, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise MassiveError(f"Massive minute bar {name} is invalid.") from None
    if not result.is_finite() or result <= 0:
        raise MassiveError(f"Massive minute bar {name} is invalid.")
    return result


def _minute_bar(value: dict[str, Any]) -> MassiveMinuteBar:
    timestamp = value.get("t")
    transactions = value.get("n")
    if (
        isinstance(timestamp, bool)
        or not isinstance(timestamp, (int, float))
        or type(transactions) is not int
        or transactions <= 0
    ):
        raise MassiveError("Massive minute bar identity is invalid.")
    started_at = datetime.fromtimestamp(float(timestamp) / 1000, tz=UTC)
    if started_at.second or started_at.microsecond:
        raise MassiveError("Massive minute bar timestamp is not minute-aligned.")
    bar = MassiveMinuteBar(
        started_at=started_at,
        open=_positive_decimal(value.get("o"), "open"),
        high=_positive_decimal(value.get("h"), "high"),
        low=_positive_decimal(value.get("l"), "low"),
        close=_positive_decimal(value.get("c"), "close"),
        volume=_positive_decimal(value.get("v"), "volume"),
        vwap=_positive_decimal(value.get("vw"), "vwap"),
        transactions=transactions,
    )
    if (
        bar.low > min(bar.open, bar.close)
        or bar.high < max(bar.open, bar.close)
        or bar.low > bar.high
    ):
        raise MassiveError("Massive minute bar OHLC values are inconsistent.")
    return bar
