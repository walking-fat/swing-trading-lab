"""Strict read-only Alpaca stock snapshot adapter for plan activation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,14}$")


class AlpacaMarketDataError(RuntimeError):
    """A redacted Alpaca market-data request or response failure."""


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
        try:
            response = self._client.get(
                f"/v2/stocks/{normalized_symbol}/snapshot",
                params={"feed": self._feed, "currency": "USD"},
            )
        except httpx.HTTPError:
            raise AlpacaMarketDataError("Alpaca market-data request failed.") from None
        if response.is_error:
            raise AlpacaMarketDataError(
                f"Alpaca market-data request failed with HTTP {response.status_code}."
            )
        try:
            payload = response.json()
        except (ValueError, UnicodeError):
            raise AlpacaMarketDataError("Alpaca market-data response is invalid.") from None
        if not isinstance(payload, dict):
            raise AlpacaMarketDataError("Alpaca market-data response is invalid.")
        response_symbol = payload.get("symbol")
        if response_symbol is not None and response_symbol != normalized_symbol:
            raise ValueError("Alpaca snapshot symbol does not match the request.")
        quote = _object(payload.get("latestQuote"), "latestQuote")
        trade = _object(payload.get("latestTrade"), "latestTrade")
        bid = _positive_decimal(quote.get("bp"), "latestQuote.bp")
        ask = _positive_decimal(quote.get("ap"), "latestQuote.ap")
        if ask <= bid:
            raise ValueError("Alpaca latest quote must have ask greater than bid.")
        return AlpacaActivationSnapshot(
            symbol=normalized_symbol,
            feed=self._feed,
            bid=bid,
            ask=ask,
            last_trade=_positive_decimal(trade.get("p"), "latestTrade.p"),
            quote_at=_timestamp(quote.get("t"), "latestQuote.t"),
            trade_at=_timestamp(trade.get("t"), "latestTrade.t"),
            quote_conditions=_conditions(quote.get("c"), "latestQuote.c"),
            trade_conditions=_conditions(trade.get("c"), "latestTrade.c"),
        )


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
