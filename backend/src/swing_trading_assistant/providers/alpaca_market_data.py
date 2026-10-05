"""Strict read-only Alpaca stock snapshot adapter for plan activation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.http_retry import read_with_retry

_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,14}$")


class AlpacaMarketDataError(RuntimeError):
    """A redacted Alpaca market-data request or response failure."""


_REASON_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


def _interval_code(feed: str, code: str) -> str:
    """Fixed, feed-qualified reason code; never derived from provider data."""
    prefix = feed.upper() if feed in {"iex", "sip"} else "UNKNOWN_FEED"
    value = f"{prefix}_{code}"
    return value if _REASON_CODE.fullmatch(value) else "UNKNOWN_FEED_INTERVAL_INVALID"


class AlpacaIntervalDataError(AlpacaMarketDataError):
    """A redacted interval-read failure carrying one fixed reason code."""

    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class AlpacaIntervalValueError(ValueError):
    """A redacted interval request/record rejection carrying one fixed reason code."""

    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class AlpacaActivationSnapshot:
    symbol: str
    feed: str
    bid: Decimal
    ask: Decimal
    last_trade: Decimal
    quote_at: datetime
    trade_at: datetime
    quote_conditions: tuple[str, ...]
    trade_conditions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AlpacaExitSnapshot:
    """Independent source quote/trade evidence, not execution authorization.

    No receipt timestamp replaces a source timestamp. Age and future-clock
    checks belong to the selected action's validator immediately before use.
    """

    symbol: str
    feed: str
    bid: Decimal
    ask: Decimal
    last_trade: Decimal | None
    quote_at: datetime
    trade_at: datetime | None
    quote_conditions: tuple[str, ...]
    trade_conditions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AlpacaIntervalTrade:
    symbol: str
    trade_id: int
    exchange: str
    price: Decimal
    size: int
    trade_at: datetime
    conditions: tuple[str, ...]
    tape: str


@dataclass(frozen=True, slots=True)
class AlpacaIntervalTrades:
    """Completely paginated inclusive interval from one pinned Alpaca feed."""

    symbols: tuple[str, ...]
    feed: str
    started_at: datetime
    ended_at: datetime
    trades: dict[str, tuple[AlpacaIntervalTrade, ...]]
    page_count: int
    page_hashes: tuple[str, ...]
    source_hash: str
    complete: bool = True


@dataclass(frozen=True, slots=True)
class AlpacaIntervalQuote:
    symbol: str
    ask_exchange: str
    ask: Decimal
    ask_size: int
    bid_exchange: str
    bid: Decimal
    bid_size: int
    quote_at: datetime
    conditions: tuple[str, ...]
    tape: str


@dataclass(frozen=True, slots=True)
class AlpacaIntervalQuotes:
    """Completely paginated inclusive quote interval from one pinned Alpaca feed."""

    symbols: tuple[str, ...]
    feed: str
    started_at: datetime
    ended_at: datetime
    quotes: dict[str, tuple[AlpacaIntervalQuote, ...]]
    page_count: int
    page_hashes: tuple[str, ...]
    source_hash: str
    complete: bool = True
    # Locked or crossed quotes (ask <= bid) dropped from ``quotes``; hashed.
    skipped_non_positive_spread: int = 0


_MAX_INTERVAL = timedelta(days=1)
_MAX_INTERVAL_PAGES = 64
_INTERVAL_PAGE_SIZE = 10_000


class AlpacaMarketDataClient:
    """Read the latest quote and trade from the pinned official data host."""

    OFFICIAL_BASE_URL = "https://data.alpaca.markets"
    REALTIME_FEEDS = frozenset({"iex", "sip"})

    def __init__(
        self,
        key_id: str,
        secret: str,
        base_url: str = OFFICIAL_BASE_URL,
        *,
        feed: str = "iex",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if base_url.rstrip("/") != self.OFFICIAL_BASE_URL:
            raise ValueError("Alpaca market data only permits the official endpoint.")
        normalized_feed = feed.lower()
        if normalized_feed not in self.REALTIME_FEEDS:
            raise ValueError("Plan activation requires the iex or sip real-time feed.")
        self._feed = normalized_feed
        self._client = httpx.Client(
            base_url=self.OFFICIAL_BASE_URL,
            headers={
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret,
            },
            timeout=httpx.Timeout(10.0, connect=3.0),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot:
        normalized_symbol = symbol.strip().upper()
        if not _SYMBOL.fullmatch(normalized_symbol):
            raise ValueError("Invalid equity symbol.")
        payload = self._request_payload(
            f"/v2/stocks/{normalized_symbol}/snapshot",
            params={"feed": self._feed, "currency": "USD"},
        )
        return _parse_snapshot(payload, symbol=normalized_symbol, feed=self._feed)

    def exit_snapshot(self, symbol: str) -> AlpacaExitSnapshot:
        """Read one snapshot without requiring a trade for quote-only actions."""
        normalized_symbol = symbol.strip().upper()
        if not _SYMBOL.fullmatch(normalized_symbol):
            raise ValueError("Invalid equity symbol.")
        payload = self._request_payload(
            f"/v2/stocks/{normalized_symbol}/snapshot",
            params={"feed": self._feed, "currency": "USD"},
        )
        return _parse_exit_snapshot(payload, symbol=normalized_symbol, feed=self._feed)

    def activation_snapshots(self, symbols: Sequence[str]) -> dict[str, AlpacaActivationSnapshot]:
        """Read one strict, complete multi-symbol activation snapshot.

        A partial provider response is not useful as execution-coverage evidence,
        so every requested symbol must be present exactly once and fully typed.
        The single-symbol method remains the final fresh recheck before a claim.
        """
        normalized = tuple(symbol.strip().upper() for symbol in symbols)
        if (
            not normalized
            or len(normalized) > 24
            or len(set(normalized)) != len(normalized)
            or any(not _SYMBOL.fullmatch(symbol) for symbol in normalized)
        ):
            raise ValueError("Batch activation symbols must be 1-24 unique equities.")
        payload = self._request_payload(
            "/v2/stocks/snapshots",
            params={
                "symbols": ",".join(normalized),
                "feed": self._feed,
                "currency": "USD",
            },
        )
        if set(payload) != set(normalized):
            raise AlpacaMarketDataError("Alpaca batch snapshot response is incomplete.")
        return {
            symbol: _parse_snapshot(
                _object(payload[symbol], symbol), symbol=symbol, feed=self._feed
            )
            for symbol in normalized
        }

    def interval_trades(
        self,
        symbols: Sequence[str],
        *,
        start: datetime,
        end: datetime,
    ) -> AlpacaIntervalTrades:
        """Read every trade in Alpaca's documented inclusive time interval."""
        normalized = tuple(symbol.strip().upper() for symbol in symbols)
        started_at = _aware_utc(start, "start")
        ended_at = _aware_utc(end, "end")
        if (
            not normalized
            or len(normalized) > 24
            or len(set(normalized)) != len(normalized)
            or any(not _SYMBOL.fullmatch(symbol) for symbol in normalized)
            or started_at > ended_at
            or ended_at - started_at > _MAX_INTERVAL
        ):
            raise AlpacaIntervalValueError(
                "Historical trade interval is invalid.",
                reason_code=_interval_code(self._feed, "TRADES_REQUEST_INVALID"),
            )
        collected: dict[str, list[AlpacaIntervalTrade]] = {
            symbol: [] for symbol in normalized
        }
        # SIP trade ids are unique per reporting exchange, not per symbol.
        seen_trade_keys: set[tuple[str, str, int]] = set()
        seen_page_tokens: set[str] = set()
        page_token: str | None = None
        page_count = 0
        page_hashes: list[str] = []
        for _ in range(_MAX_INTERVAL_PAGES):
            params = {
                "symbols": ",".join(normalized),
                "start": _rfc3339(started_at),
                "end": _rfc3339(ended_at),
                "limit": str(_INTERVAL_PAGE_SIZE),
                "feed": self._feed,
                "currency": "USD",
                "sort": "asc",
            }
            if page_token is not None:
                params["page_token"] = page_token
            payload = self._request_payload("/v2/stocks/trades", params=params)
            page_count += 1
            page_hashes.append(_payload_hash(payload))
            raw_trades = payload.get("trades")
            if not isinstance(raw_trades, dict):
                diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
                raise AlpacaIntervalDataError(
                    "Alpaca historical trades response is invalid.",
                    reason_code=_interval_code(self._feed, "TRADES_RESPONSE_INVALID"),
                )
            if any(symbol not in normalized for symbol in raw_trades):
                diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
                raise AlpacaIntervalDataError(
                    "Alpaca historical trades response is invalid.",
                    reason_code=_interval_code(self._feed, "TRADES_RESPONSE_INVALID"),
                )
            for symbol, values in raw_trades.items():
                if not isinstance(values, list):
                    raise AlpacaIntervalDataError(
                        "Alpaca historical trades response is invalid.",
                        reason_code=_interval_code(self._feed, "TRADES_RESPONSE_INVALID"),
                    )
                for value in values:
                    trade = _parse_interval_trade(value, symbol=symbol, feed=self._feed)
                    if not started_at <= trade.trade_at <= ended_at:
                        raise AlpacaIntervalDataError(
                            "Alpaca historical trade is outside the requested interval.",
                            reason_code=_interval_code(self._feed, "TRADES_OUTSIDE_INTERVAL"),
                        )
                    key = (symbol, trade.exchange, trade.trade_id)
                    if key in seen_trade_keys:
                        raise AlpacaIntervalDataError(
                            "Alpaca historical trades pagination overlaps.",
                            reason_code=_interval_code(self._feed, "TRADES_PAGINATION_OVERLAP"),
                        )
                    seen_trade_keys.add(key)
                    collected[symbol].append(trade)
            next_token = payload.get("next_page_token")
            if next_token is None:
                break
            if (
                not isinstance(next_token, str)
                or not next_token
                or next_token in seen_page_tokens
            ):
                raise AlpacaIntervalDataError(
                    "Alpaca historical trades pagination is ambiguous.",
                    reason_code=_interval_code(self._feed, "TRADES_PAGINATION_AMBIGUOUS"),
                )
            seen_page_tokens.add(next_token)
            page_token = next_token
        else:
            raise AlpacaIntervalDataError(
                "Alpaca historical trades pagination is incomplete.",
                reason_code=_interval_code(self._feed, "TRADES_PAGINATION_INCOMPLETE"),
            )
        ordered: dict[str, tuple[AlpacaIntervalTrade, ...]] = {}
        for symbol in normalized:
            values = tuple(collected[symbol])
            # Alpaca sorts by timestamp only; same-timestamp trades from
            # different exchanges carry unrelated ids (PS-090).
            if values != tuple(sorted(values, key=lambda item: item.trade_at)):
                raise AlpacaIntervalDataError(
                    "Alpaca historical trades are not ordered.",
                    reason_code=_interval_code(self._feed, "TRADES_UNORDERED"),
                )
            ordered[symbol] = values
        source = {
            "schema_version": "alpaca-interval-trades-v1",
            "symbols": normalized,
            "feed": self._feed,
            "started_at": started_at,
            "ended_at": ended_at,
            "trades": {
                symbol: [
                    {
                        "trade_id": item.trade_id,
                        "exchange": item.exchange,
                        "price": str(item.price),
                        "size": item.size,
                        "trade_at": item.trade_at,
                        "conditions": item.conditions,
                        "tape": item.tape,
                    }
                    for item in values
                ]
                for symbol, values in ordered.items()
            },
            "page_count": page_count,
            "page_hashes": page_hashes,
            "complete": True,
        }
        source_hash = hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        return AlpacaIntervalTrades(
            symbols=normalized,
            feed=self._feed,
            started_at=started_at,
            ended_at=ended_at,
            trades=ordered,
            page_count=page_count,
            page_hashes=tuple(page_hashes),
            source_hash=source_hash,
        )

    def interval_quotes(
        self,
        symbols: Sequence[str],
        *,
        start: datetime,
        end: datetime,
    ) -> AlpacaIntervalQuotes:
        """Read every quote in Alpaca's documented inclusive time interval."""
        normalized = tuple(symbol.strip().upper() for symbol in symbols)
        started_at = _aware_utc(start, "start")
        ended_at = _aware_utc(end, "end")
        if (
            not normalized
            or len(normalized) > 24
            or len(set(normalized)) != len(normalized)
            or any(not _SYMBOL.fullmatch(symbol) for symbol in normalized)
            or started_at > ended_at
            or ended_at - started_at > _MAX_INTERVAL
        ):
            raise AlpacaIntervalValueError(
                "Historical quote interval is invalid.",
                reason_code=_interval_code(self._feed, "QUOTES_REQUEST_INVALID"),
            )
        collected: dict[str, list[AlpacaIntervalQuote]] = {
            symbol: [] for symbol in normalized
        }
        seen_quote_keys: set[tuple[object, ...]] = set()
        skipped_non_positive_spread = 0
        seen_page_tokens: set[str] = set()
        page_token: str | None = None
        page_count = 0
        page_hashes: list[str] = []
        for _ in range(_MAX_INTERVAL_PAGES):
            params = {
                "symbols": ",".join(normalized),
                "start": _rfc3339(started_at),
                "end": _rfc3339(ended_at),
                "limit": str(_INTERVAL_PAGE_SIZE),
                "feed": self._feed,
                "currency": "USD",
                "sort": "asc",
            }
            if page_token is not None:
                params["page_token"] = page_token
            payload = self._request_payload("/v2/stocks/quotes", params=params)
            page_count += 1
            page_hashes.append(_payload_hash(payload))
            raw_quotes = payload.get("quotes")
            if not isinstance(raw_quotes, dict):
                diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
                raise AlpacaIntervalDataError(
                    "Alpaca historical quotes response is invalid.",
                    reason_code=_interval_code(self._feed, "QUOTES_RESPONSE_INVALID"),
                )
            if any(symbol not in normalized for symbol in raw_quotes):
                diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
                raise AlpacaIntervalDataError(
                    "Alpaca historical quotes response is invalid.",
                    reason_code=_interval_code(self._feed, "QUOTES_RESPONSE_INVALID"),
                )
            for symbol, values in raw_quotes.items():
                if not isinstance(values, list):
                    raise AlpacaIntervalDataError(
                        "Alpaca historical quotes response is invalid.",
                        reason_code=_interval_code(self._feed, "QUOTES_RESPONSE_INVALID"),
                    )
                for value in values:
                    quote = _parse_interval_quote(value, symbol=symbol, feed=self._feed)
                    if not started_at <= quote.quote_at <= ended_at:
                        raise AlpacaIntervalDataError(
                            "Alpaca historical quote is outside the requested interval.",
                            reason_code=_interval_code(self._feed, "QUOTES_OUTSIDE_INTERVAL"),
                        )
                    key = (
                        symbol,
                        quote.quote_at,
                        quote.ask_exchange,
                        quote.ask,
                        quote.ask_size,
                        quote.bid_exchange,
                        quote.bid,
                        quote.bid_size,
                        quote.conditions,
                        quote.tape,
                    )
                    if key in seen_quote_keys:
                        raise AlpacaIntervalDataError(
                            "Alpaca historical quotes pagination overlaps.",
                            reason_code=_interval_code(self._feed, "QUOTES_PAGINATION_OVERLAP"),
                        )
                    seen_quote_keys.add(key)
                    if quote.ask <= quote.bid:
                        # Not a usable two-sided quote; never evidence for a
                        # fill or a spread, but counted and hashed.
                        skipped_non_positive_spread += 1
                        continue
                    collected[symbol].append(quote)
            next_token = payload.get("next_page_token")
            if next_token is None:
                break
            if (
                not isinstance(next_token, str)
                or not next_token
                or next_token in seen_page_tokens
            ):
                raise AlpacaIntervalDataError(
                    "Alpaca historical quotes pagination is ambiguous.",
                    reason_code=_interval_code(self._feed, "QUOTES_PAGINATION_AMBIGUOUS"),
                )
            seen_page_tokens.add(next_token)
            page_token = next_token
        else:
            raise AlpacaIntervalDataError(
                "Alpaca historical quotes pagination is incomplete.",
                reason_code=_interval_code(self._feed, "QUOTES_PAGINATION_INCOMPLETE"),
            )
        ordered: dict[str, tuple[AlpacaIntervalQuote, ...]] = {}
        for symbol in normalized:
            values = tuple(collected[symbol])
            if values != tuple(sorted(values, key=lambda item: item.quote_at)):
                raise AlpacaIntervalDataError(
                    "Alpaca historical quotes are not ordered.",
                    reason_code=_interval_code(self._feed, "QUOTES_UNORDERED"),
                )
            ordered[symbol] = values
        source = {
            "schema_version": "alpaca-interval-quotes-v2",
            "symbols": normalized,
            "feed": self._feed,
            "started_at": started_at,
            "ended_at": ended_at,
            "quotes": {
                symbol: [
                    {
                        "ask_exchange": item.ask_exchange,
                        "ask": str(item.ask),
                        "ask_size": item.ask_size,
                        "bid_exchange": item.bid_exchange,
                        "bid": str(item.bid),
                        "bid_size": item.bid_size,
                        "quote_at": item.quote_at,
                        "conditions": item.conditions,
                        "tape": item.tape,
                    }
                    for item in values
                ]
                for symbol, values in ordered.items()
            },
            "skipped_non_positive_spread": skipped_non_positive_spread,
            "page_count": page_count,
            "page_hashes": page_hashes,
            "complete": True,
        }
        source_hash = hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        return AlpacaIntervalQuotes(
            symbols=normalized,
            feed=self._feed,
            started_at=started_at,
            ended_at=ended_at,
            quotes=ordered,
            page_count=page_count,
            page_hashes=tuple(page_hashes),
            source_hash=source_hash,
            skipped_non_positive_spread=skipped_non_positive_spread,
        )

    def _request_payload(self, path: str, *, params: dict[str, str]) -> dict[str, Any]:
        try:
            def send() -> httpx.Response:
                with diagnostics.request("alpaca_market_data"):
                    return self._client.get(path, params=params)

            response = read_with_retry("GET", send)
        except httpx.HTTPError:
            raise AlpacaMarketDataError("Alpaca market-data request failed.") from None
        if response.is_error:
            diagnostics.event(
                "HTTP_ERROR", http_status=response.status_code, provider="alpaca_market_data")
            raise AlpacaMarketDataError(
                f"Alpaca market-data request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
        except (ValueError, UnicodeError):
            diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
            raise AlpacaMarketDataError("Alpaca market-data response is invalid.") from None
        if not isinstance(payload, dict):
            diagnostics.event("INVALID_RESPONSE", provider="alpaca_market_data")
            raise AlpacaMarketDataError("Alpaca market-data response is invalid.")
        return dict(payload)


@diagnostics.parsed_response
def _parse_snapshot(payload: dict[str, Any], *, symbol: str, feed: str) -> AlpacaActivationSnapshot:
    response_symbol = payload.get("symbol")
    if response_symbol is not None and response_symbol != symbol:
        raise ValueError("Alpaca snapshot symbol does not match the request.")
    quote = _object(payload.get("latestQuote"), "latestQuote")
    trade = _object(payload.get("latestTrade"), "latestTrade")
    bid = _positive_decimal(quote.get("bp"), "latestQuote.bp")
    ask = _positive_decimal(quote.get("ap"), "latestQuote.ap")
    if ask <= bid:
        raise ValueError("Alpaca latest quote must have ask greater than bid.")
    return AlpacaActivationSnapshot(
        symbol=symbol,
        feed=feed,
        bid=bid,
        ask=ask,
        last_trade=_positive_decimal(trade.get("p"), "latestTrade.p"),
        quote_at=_timestamp(quote.get("t"), "latestQuote.t"),
        trade_at=_timestamp(trade.get("t"), "latestTrade.t"),
        quote_conditions=_conditions(quote.get("c"), "latestQuote.c"),
        trade_conditions=_conditions(trade.get("c"), "latestTrade.c"),
    )


def _parse_exit_snapshot(payload: dict[str, Any], *, symbol: str, feed: str) -> AlpacaExitSnapshot:
    response_symbol = payload.get("symbol")
    if response_symbol is not None and response_symbol != symbol:
        raise ValueError("Alpaca snapshot symbol does not match the request.")
    quote = _object(payload.get("latestQuote"), "latestQuote")
    bid = _positive_decimal(quote.get("bp"), "latestQuote.bp")
    ask = _positive_decimal(quote.get("ap"), "latestQuote.ap")
    if ask <= bid:
        raise ValueError("Alpaca latest quote must have ask greater than bid.")
    raw_trade = payload.get("latestTrade")
    trade = _object(raw_trade, "latestTrade") if raw_trade is not None else None
    return AlpacaExitSnapshot(
        symbol=symbol,
        feed=feed,
        bid=bid,
        ask=ask,
        last_trade=(_positive_decimal(trade.get("p"), "latestTrade.p")
                    if trade is not None else None),
        quote_at=_timestamp(quote.get("t"), "latestQuote.t"),
        trade_at=_timestamp(trade.get("t"), "latestTrade.t") if trade is not None else None,
        quote_conditions=_conditions(quote.get("c"), "latestQuote.c"),
        trade_conditions=_conditions(trade.get("c"), "latestTrade.c") if trade is not None else (),
    )


def _payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _parse_interval_trade(
    value: Any, *, symbol: str, feed: str
) -> AlpacaIntervalTrade:
    try:
        return _parse_interval_trade_fields(value, symbol=symbol)
    except AlpacaIntervalValueError as error:
        raise AlpacaIntervalValueError(
            str(error), reason_code=_interval_code(feed, error.reason_code)
        ) from None
    except ValueError:
        raise AlpacaIntervalValueError(
            "Alpaca historical trade value is invalid.",
            reason_code=_interval_code(feed, "TRADE_VALUE_INVALID"),
        ) from None


def _parse_interval_trade_fields(value: Any, *, symbol: str) -> AlpacaIntervalTrade:
    trade = _object(value, "trade")
    trade_id = trade.get("i")
    size = trade.get("s")
    exchange = trade.get("x")
    tape = trade.get("z")
    if (
        type(trade_id) is not int
        or trade_id < 0
        or type(size) is not int
        or size <= 0
        or not isinstance(exchange, str)
        or not exchange
        or not isinstance(tape, str)
        or not tape
    ):
        raise AlpacaIntervalValueError(
            "Alpaca historical trade identity is invalid.",
            reason_code="TRADE_IDENTITY_INVALID",
        )
    return AlpacaIntervalTrade(
        symbol=symbol,
        trade_id=trade_id,
        exchange=exchange,
        price=_positive_decimal(trade.get("p"), "trade.p"),
        size=size,
        trade_at=_timestamp(trade.get("t"), "trade.t").astimezone(UTC),
        conditions=_conditions(trade.get("c"), "trade.c"),
        tape=tape,
    )


def _parse_interval_quote(
    value: Any, *, symbol: str, feed: str
) -> AlpacaIntervalQuote:
    try:
        return _parse_interval_quote_fields(value, symbol=symbol)
    except AlpacaIntervalValueError as error:
        raise AlpacaIntervalValueError(
            str(error), reason_code=_interval_code(feed, error.reason_code)
        ) from None
    except ValueError:
        raise AlpacaIntervalValueError(
            "Alpaca historical quote value is invalid.",
            reason_code=_interval_code(feed, "QUOTE_VALUE_INVALID"),
        ) from None


def _parse_interval_quote_fields(value: Any, *, symbol: str) -> AlpacaIntervalQuote:
    quote = _object(value, "quote")
    ask_exchange = quote.get("ax")
    bid_exchange = quote.get("bx")
    ask_size = quote.get("as")
    bid_size = quote.get("bs")
    tape = quote.get("z")
    if (
        not isinstance(ask_exchange, str)
        or not ask_exchange
        or not isinstance(bid_exchange, str)
        or not bid_exchange
        or type(ask_size) is not int
        or ask_size <= 0
        or type(bid_size) is not int
        or bid_size <= 0
        or not isinstance(tape, str)
        or not tape
    ):
        raise AlpacaIntervalValueError(
            "Alpaca historical quote identity is invalid.",
            reason_code="QUOTE_IDENTITY_INVALID",
        )
    bid = _positive_decimal(quote.get("bp"), "quote.bp")
    ask = _positive_decimal(quote.get("ap"), "quote.ap")
    # A locked or crossed quote (ask <= bid) is routine on the consolidated SIP
    # feed.  The caller drops it from the interval and counts it instead of
    # rejecting the whole interval (PS-090).
    return AlpacaIntervalQuote(
        symbol=symbol,
        ask_exchange=ask_exchange,
        ask=ask,
        ask_size=ask_size,
        bid_exchange=bid_exchange,
        bid=bid,
        bid_size=bid_size,
        quote_at=_timestamp(quote.get("t"), "quote.t"),
        conditions=_conditions(quote.get("c"), "quote.c"),
        tape=tape,
    )


def _aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def _rfc3339(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Alpaca snapshot {name} must be an object.")
    return dict(value)


def _positive_decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"Alpaca snapshot {name} must be a positive decimal.")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Alpaca snapshot {name} must be a positive decimal.") from None
    if not result.is_finite() or result <= 0:
        raise ValueError(f"Alpaca snapshot {name} must be a positive decimal.")
    return result


def _timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Alpaca snapshot {name} must be an RFC3339 timestamp.")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Alpaca snapshot {name} must be an RFC3339 timestamp.") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"Alpaca snapshot {name} must include a timezone.")
    return result


def _conditions(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Alpaca snapshot {name} must be an array of strings.")
    return tuple(value)
