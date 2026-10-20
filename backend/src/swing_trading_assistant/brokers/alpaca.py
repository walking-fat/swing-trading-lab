"""Safety-bounded Alpaca Paper capability and order adapter.

The client is pinned to Alpaca's Paper host. Order submission performs exactly
one POST with a deterministic client order ID; an ambiguous transport failure is
never retried blindly.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

import httpx

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.http_retry import read_with_retry


class AlpacaPaperError(RuntimeError):
    """A redacted Alpaca Paper request or response failure.

    PS-101: a definitive order rejection keeps the broker's HTTP status and
    Alpaca's own error code and message (sanitized, bounded, never headers,
    request bodies or credentials) so a rejected attempt is diagnosable.
    """

    def __init__(
        self,
        message: str = "",
        *,
        http_status: int | None = None,
        broker_error_code: str | None = None,
        broker_error_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.broker_error_code = broker_error_code
        self.broker_error_message = broker_error_message

    def rejection_details(self) -> dict[str, object]:
        """Stable, secret-free facts for an append-only REJECTED attempt event."""
        details: dict[str, object] = {}
        if self.http_status is not None:
            details["http_status"] = self.http_status
        if self.broker_error_code is not None:
            details["broker_error_code"] = self.broker_error_code
        if self.broker_error_message is not None:
            details["broker_error_message"] = self.broker_error_message
        return details


class AlpacaPaperAmbiguousSubmission(AlpacaPaperError):
    """The POST may have reached Alpaca and must be reconciled by client ID."""


class AlpacaPaperOrderNotFound(AlpacaPaperError):
    """A broker or client order lookup definitively returned HTTP 404."""


class PaperOrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class PaperOrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class PaperTimeInForce(StrEnum):
    DAY = "day"
    GTC = "gtc"


class AlpacaPositionSide(StrEnum):
    LONG = "long"
    SHORT = "short"


class AlpacaOrderStatusClass(StrEnum):
    """Lossless-enough lifecycle class for execution's explicit state mapper."""

    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    REPLACE_PENDING = "REPLACE_PENDING"
    TERMINAL_UNFILLED = "TERMINAL_UNFILLED"
    REPLACED = "REPLACED"
    SPECIAL_REVIEW = "SPECIAL_REVIEW"


@dataclass(frozen=True, slots=True)
class AlpacaPaperAccount:
    """Trading-policy fields only; account identifiers are intentionally omitted."""

    status: str
    currency: str
    trading_blocked: bool
    account_blocked: bool
    trade_suspended_by_user: bool
    cash: Decimal
    equity: Decimal
    non_marginable_buying_power: Decimal


@dataclass(frozen=True, slots=True)
class PaperOrderRequest:
    """A whole-share Paper order with an upstream policy-approved side."""

    symbol: str
    quantity: int
    side: PaperOrderSide
    order_type: PaperOrderType
    time_in_force: PaperTimeInForce
    idempotency_key: str
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class AlpacaPaperOrder:
    """Validated broker observation without raw account or credential fields."""

    broker_order_id: str
    client_order_id: str
    symbol: str
    quantity: Decimal
    filled_quantity: Decimal
    side: PaperOrderSide
    order_type: str
    time_in_force: str
    status: str
    limit_price: Decimal | None
    stop_price: Decimal | None
    submitted_at: str | None
    filled_at: str | None
    canceled_at: str | None


@dataclass(frozen=True, slots=True)
class AlpacaPaperPosition:
    """Validated broker position used as reconciliation truth."""

    asset_id: str
    symbol: str
    quantity: Decimal
    available_quantity: Decimal
    side: AlpacaPositionSide
    average_entry_price: Decimal
    current_price: Decimal
    market_value: Decimal


@dataclass(frozen=True, slots=True)
class AlpacaPaperFill:
    """Validated FILL activity without a retained raw account payload."""

    activity_id: str
    broker_order_id: str
    symbol: str
    side: PaperOrderSide
    quantity: Decimal
    price: Decimal
    cumulative_quantity: Decimal
    leaves_quantity: Decimal
    transaction_at: datetime
    order_status: str


_SYMBOL_PATTERN = re.compile(r"[A-Z][A-Z0-9.-]{0,14}\Z")
_ORDER_STATUSES = frozenset(
    {
        "accepted",
        "accepted_for_bidding",
        "calculated",
        "canceled",
        "done_for_day",
        "expired",
        "filled",
        "new",
        "partially_filled",
        "pending_cancel",
        "pending_new",
        "pending_replace",
        "rejected",
        "replaced",
        "stopped",
        "suspended",
    }
)
_LIST_STATUSES = frozenset({"open", "closed", "all"})
_LIST_DIRECTIONS = frozenset({"asc", "desc"})
_OBSERVED_ORDER_TYPES = frozenset({"limit", "market", "stop", "stop_limit", "trailing_stop"})
_OBSERVED_TIME_IN_FORCE = frozenset({"cls", "day", "fok", "gtc", "ioc", "opg"})
_STATUS_CLASSES = {
    "accepted": AlpacaOrderStatusClass.WORKING,
    "accepted_for_bidding": AlpacaOrderStatusClass.WORKING,
    "new": AlpacaOrderStatusClass.WORKING,
    "pending_new": AlpacaOrderStatusClass.WORKING,
    "partially_filled": AlpacaOrderStatusClass.PARTIALLY_FILLED,
    "filled": AlpacaOrderStatusClass.FILLED,
    "pending_cancel": AlpacaOrderStatusClass.CANCEL_PENDING,
    "pending_replace": AlpacaOrderStatusClass.REPLACE_PENDING,
    "canceled": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
    "expired": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
    "rejected": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
    "replaced": AlpacaOrderStatusClass.REPLACED,
    "calculated": AlpacaOrderStatusClass.SPECIAL_REVIEW,
    "done_for_day": AlpacaOrderStatusClass.SPECIAL_REVIEW,
    "stopped": AlpacaOrderStatusClass.SPECIAL_REVIEW,
    "suspended": AlpacaOrderStatusClass.SPECIAL_REVIEW,
}
type QueryParams = dict[str, str | int | float | bool | None]


def client_order_id_for(idempotency_key: str) -> str:
    """Return a stable, non-reversible Alpaca client ID for an internal key."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency_key must be a non-empty string.")
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    return f"sta-v1-{digest[:40]}"


def classify_order_status(status: str) -> AlpacaOrderStatusClass:
    """Classify every accepted Alpaca status without inventing terminality."""
    if not isinstance(status, str):
        raise ValueError("Alpaca order status must be a string.")
    try:
        return _STATUS_CLASSES[status.strip().lower()]
    except KeyError:
        raise ValueError("Unsupported Alpaca order status.") from None


class AlpacaPaperClient:
    PAPER_BASE_URL = "https://paper-api.alpaca.markets"

    def __init__(
        self,
        key_id: str,
        secret: str,
        base_url: str = PAPER_BASE_URL,
        *,
        order_submission_enabled: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if base_url.rstrip("/") != self.PAPER_BASE_URL:
            raise ValueError("AlpacaPaperClient only permits the official Paper endpoint.")
        if not isinstance(order_submission_enabled, bool):
            raise ValueError("order_submission_enabled must be boolean.")
        self._order_submission_enabled = order_submission_enabled
        self._client = httpx.Client(
            base_url=self.PAPER_BASE_URL,
            headers={
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret,
            },
            timeout=httpx.Timeout(20.0, connect=5.0),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def account(self) -> AlpacaPaperAccount:
        """Read a typed policy snapshot without retaining account identifiers."""
        return _parse_account(self._request_object("GET", "/v2/account", action="read account"))

    def clock(self) -> dict[str, Any]:
        return self._request_object("GET", "/v2/clock", action="read clock")

    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        """Read the exchange calendar; this method has no order side effect."""
        payload = self._request_json(
            "GET",
            "/v2/calendar",
            action="read calendar",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise AlpacaPaperError("Alpaca Paper calendar response is invalid.")
        return [dict(item) for item in payload]

    def calendar_response(self, start: date, end: date) -> tuple[int, bytes]:
        """The raw ``/v2/calendar`` body exactly as received (closure evidence, W-05c).

        Read-only, with the same bounded retry as :meth:`calendar`. The body is
        returned byte for byte so it can be archived and hashed; parsing and
        validation are the caller's (``validate_closure_evidence``).
        """
        params: QueryParams = {"start": start.isoformat(), "end": end.isoformat()}
        try:
            def send() -> httpx.Response:
                with diagnostics.request("alpaca_paper"):
                    return self._client.request("GET", "/v2/calendar", params=params)

            response = read_with_retry("GET", send)
        except httpx.HTTPError:
            raise AlpacaPaperError("Alpaca Paper read calendar request failed.") from None
        if response.is_error:
            diagnostics.event(
                "HTTP_ERROR", http_status=response.status_code, provider="alpaca_paper")
            raise AlpacaPaperError(
                f"Alpaca Paper read calendar failed with HTTP {response.status_code}."
            )
        return response.status_code, response.content

    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder:
        """Submit once; reconcile ambiguous failures with the derived client ID."""
        if not self._order_submission_enabled:
            raise AlpacaPaperError("Alpaca Paper order submission is disabled.")
        payload, expected_client_order_id = _submission_payload(order)
        try:
            response = self._client.post("/v2/orders", json=payload)
        except httpx.HTTPError:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper submission outcome is unknown; reconcile by client order ID."
            ) from None
        if response.status_code in {408, 409, 425, 429} or response.status_code >= 500:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper submission outcome is unknown; reconcile by client order ID."
            )
        if response.is_error:
            code, message = _broker_error_details(response)
            raise AlpacaPaperError(
                f"Alpaca Paper submit order failed with HTTP {response.status_code}.",
                http_status=response.status_code,
                broker_error_code=code,
                broker_error_message=message,
            )
        try:
            result = _response_json(response, "submit order")
            broker_order = _parse_order(result)
        except AlpacaPaperError:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper submission returned unverifiable evidence; "
                "reconcile by client order ID."
            ) from None
        if broker_order.client_order_id != expected_client_order_id:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper submission returned unverifiable identity; "
                "reconcile by client order ID."
            )
        if (
            broker_order.symbol != payload["symbol"]
            or broker_order.quantity != Decimal(str(payload["qty"]))
            or broker_order.side.value != payload["side"]
            or broker_order.order_type != payload["type"]
            or broker_order.time_in_force != payload["time_in_force"]
            or broker_order.limit_price != _optional_payload_decimal(payload.get("limit_price"))
            or broker_order.stop_price != _optional_payload_decimal(payload.get("stop_price"))
        ):
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper submission returned unverifiable details; "
                "reconcile by client order ID."
            )
        return broker_order

    def replace_order(self, broker_order_id: str, order: PaperOrderRequest) -> AlpacaPaperOrder:
        """Atomically replace one working stop with one PATCH; never retried.

        Alpaca's ``PATCH /v2/orders/{id}`` (Paper supported) keeps the sell
        quantity reserved while it swaps the order: the old order becomes
        ``replaced`` (``replaced_by``) and a new order id is returned whose
        ``replaces`` names the old one. ``qty``, ``time_in_force``,
        ``stop_price`` and ``client_order_id`` are the replaceable fields used;
        the new client order ID is the action's deterministic ID, so an
        ambiguous outcome is resolved by client-ID lookup. A success response
        does not prove the old order did not fill first (Alpaca then rejects
        the new order); the exit state machine reads that from later facts.
        """
        if not self._order_submission_enabled:
            raise AlpacaPaperError("Alpaca Paper order mutation is disabled.")
        order_id = _broker_order_id(broker_order_id)
        if order.order_type is not PaperOrderType.STOP or order.side is not PaperOrderSide.SELL:
            raise ValueError("Only a sell stop order may be replaced.")
        payload, expected_client_order_id = _submission_payload(order)
        body = {
            "qty": payload["qty"],
            "time_in_force": payload["time_in_force"],
            "stop_price": payload["stop_price"],
            "client_order_id": expected_client_order_id,
        }
        try:
            response = self._client.patch(f"/v2/orders/{order_id}", json=body)
        except httpx.HTTPError:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper replace outcome is unknown; reconcile by client order ID."
            ) from None
        if response.status_code in {408, 409, 425, 429} or response.status_code >= 500:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper replace outcome is unknown; reconcile by client order ID."
            )
        if response.is_error:
            raise AlpacaPaperError(
                f"Alpaca Paper replace order failed with HTTP {response.status_code}."
            )
        try:
            result = _response_json(response, "replace order")
            broker_order = _parse_order(result)
            replaces = result.get("replaces") if isinstance(result, dict) else None
        except AlpacaPaperError:
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper replace returned unverifiable evidence; "
                "reconcile by client order ID."
            ) from None
        if (
            broker_order.client_order_id != expected_client_order_id
            or broker_order.broker_order_id == order_id
            or replaces != order_id
            or broker_order.symbol != payload["symbol"]
            or broker_order.quantity != Decimal(str(payload["qty"]))
            or broker_order.side.value != payload["side"]
            or broker_order.order_type != payload["type"]
            or broker_order.time_in_force != payload["time_in_force"]
            or broker_order.limit_price is not None
            or broker_order.stop_price != _optional_payload_decimal(payload["stop_price"])
        ):
            raise AlpacaPaperAmbiguousSubmission(
                "Alpaca Paper replace returned unverifiable details; "
                "reconcile by client order ID."
            )
        return broker_order

    def get_order_replaced_by(self, broker_order_id: str) -> tuple[AlpacaPaperOrder, str | None]:
        """Read one order and, when it was replaced, the id of its replacement."""
        order_id = _broker_order_id(broker_order_id)
        payload = self._request_object(
            "GET",
            f"/v2/orders/{order_id}",
            action="get order",
            order_not_found=True,
        )
        order = _parse_order(payload)
        if order.broker_order_id != order_id:
            raise AlpacaPaperError("Alpaca Paper get-order response identity is invalid.")
        replaced_by = payload.get("replaced_by")
        if replaced_by is not None:
            try:
                replaced_by = _broker_order_id(replaced_by)
            except ValueError:
                raise AlpacaPaperError("Alpaca Paper order response is invalid.") from None
        return order, replaced_by

    def cancel_order(self, broker_order_id: str) -> None:
        """Request cancellation of one broker order; no automatic retry is made."""
        if not self._order_submission_enabled:
            raise AlpacaPaperError("Alpaca Paper order mutation is disabled.")
        order_id = _broker_order_id(broker_order_id)
        try:
            response = self._client.delete(f"/v2/orders/{order_id}")
        except httpx.HTTPError:
            raise AlpacaPaperError("Alpaca Paper cancel order request failed.") from None
        if response.status_code != 204:
            raise AlpacaPaperError(
                f"Alpaca Paper cancel order failed with HTTP {response.status_code}."
            )

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder:
        order_id = _broker_order_id(broker_order_id)
        payload = self._request_object(
            "GET",
            f"/v2/orders/{order_id}",
            action="get order",
            order_not_found=True,
        )
        order = _parse_order(payload)
        if order.broker_order_id != order_id:
            raise AlpacaPaperError("Alpaca Paper get-order response identity is invalid.")
        return order

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        """Reconcile an idempotent submission without resubmitting it."""
        normalized = _client_order_id(client_order_id)
        payload = self._request_object(
            "GET",
            "/v2/orders:by_client_order_id",
            action="get order by client ID",
            params={"client_order_id": normalized},
            order_not_found=True,
        )
        order = _parse_order(payload)
        if order.client_order_id != normalized:
            raise AlpacaPaperError("Alpaca Paper client-order response identity is invalid.")
        return order

    def list_orders(
        self,
        *,
        status: str = "open",
        limit: int = 100,
        direction: str = "desc",
        after: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
    ) -> tuple[AlpacaPaperOrder, ...]:
        if status not in _LIST_STATUSES:
            raise ValueError("status must be open, closed, or all.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 through 500.")
        if direction not in _LIST_DIRECTIONS:
            raise ValueError("direction must be asc or desc.")
        params: QueryParams = {
            "status": status,
            "limit": limit,
            "direction": direction,
            "nested": "false",
        }
        if after is not None:
            if after.tzinfo is None or after.utcoffset() is None:
                raise ValueError("after must be timezone-aware.")
            params["after"] = after.isoformat()
        if symbols is not None:
            normalized_symbols = tuple(symbol.strip().upper() for symbol in symbols)
            if not normalized_symbols or any(
                not _SYMBOL_PATTERN.fullmatch(symbol) for symbol in normalized_symbols
            ):
                raise ValueError("symbols must contain valid equity symbols.")
            params["symbols"] = ",".join(dict.fromkeys(normalized_symbols))
        payload = self._request_json(
            "GET",
            "/v2/orders",
            action="list orders",
            params=params,
        )
        if not isinstance(payload, list):
            raise AlpacaPaperError("Alpaca Paper list-orders response is invalid.")
        return tuple(_parse_order(item) for item in payload)

    def list_positions(self) -> tuple[AlpacaPaperPosition, ...]:
        """Read all open Paper positions; this method cannot close a position."""
        payload = self._request_json("GET", "/v2/positions", action="list positions")
        if not isinstance(payload, list):
            raise AlpacaPaperError("Alpaca Paper positions response is invalid.")
        return tuple(_parse_position(item) for item in payload)

    def list_fill_activities(
        self,
        *,
        broker_order_id: str | None = None,
        page_size: int = 100,
        direction: str = "desc",
        page_token: str | None = None,
    ) -> tuple[AlpacaPaperFill, ...]:
        """Read one page of broker FILL activities for monotonic reconciliation."""
        if (
            isinstance(page_size, bool)
            or not isinstance(page_size, int)
            or not 1 <= page_size <= 100
        ):
            raise ValueError("page_size must be an integer from 1 through 100.")
        if direction not in _LIST_DIRECTIONS:
            raise ValueError("direction must be asc or desc.")
        params: QueryParams = {"page_size": page_size, "direction": direction}
        if broker_order_id is not None:
            params["order_id"] = _broker_order_id(broker_order_id)
        if page_token is not None:
            params["page_token"] = _page_token(page_token)
        payload = self._request_json(
            "GET",
            "/v2/account/activities/FILL",
            action="list fill activities",
            params=params,
        )
        if not isinstance(payload, list):
            raise AlpacaPaperError("Alpaca Paper fill-activities response is invalid.")
        return tuple(_parse_fill(item) for item in payload)

    def _request_object(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: QueryParams | None = None,
        order_not_found: bool = False,
    ) -> dict[str, Any]:
        payload = self._request_json(
            method,
            path,
            action=action,
            params=params,
            order_not_found=order_not_found,
        )
        if not isinstance(payload, dict):
            raise AlpacaPaperError(f"Alpaca Paper {action} response is invalid.")
        return dict(payload)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: QueryParams | None = None,
        order_not_found: bool = False,
    ) -> Any:
        try:
            # Read-only GETs get a bounded, jittered retry; mutations never do.
            def send() -> httpx.Response:
                with diagnostics.request("alpaca_paper"):
                    return self._client.request(method, path, params=params)

            response = read_with_retry(method, send)
        except httpx.HTTPError:
            raise AlpacaPaperError(f"Alpaca Paper {action} request failed.") from None
        if order_not_found and response.status_code == 404:
            raise AlpacaPaperOrderNotFound(f"Alpaca Paper {action} found no matching order.")
        if response.is_error:
            diagnostics.event(
                "HTTP_ERROR", http_status=response.status_code, provider="alpaca_paper")
            raise AlpacaPaperError(
                f"Alpaca Paper {action} failed with HTTP {response.status_code}."
            )
        return _response_json(response, action)


def _submission_payload(order: PaperOrderRequest) -> tuple[dict[str, object], str]:
    if not isinstance(order, PaperOrderRequest):
        raise TypeError("order must be a PaperOrderRequest.")
    symbol = order.symbol.strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError("symbol is invalid.")
    if (
        isinstance(order.quantity, bool)
        or not isinstance(order.quantity, int)
        or order.quantity <= 0
    ):
        raise ValueError("quantity must be a positive whole-share integer.")
    if not isinstance(order.side, PaperOrderSide):
        raise ValueError("side must be a PaperOrderSide.")
    if not isinstance(order.order_type, PaperOrderType):
        raise ValueError("order_type must be a PaperOrderType.")
    if not isinstance(order.time_in_force, PaperTimeInForce):
        raise ValueError("time_in_force must be a PaperTimeInForce.")

    limit_price = _optional_positive_decimal(order.limit_price, "limit_price")
    stop_price = _optional_positive_decimal(order.stop_price, "stop_price")
    if order.order_type is PaperOrderType.LIMIT and (limit_price is None or stop_price is not None):
        raise ValueError("limit orders require only limit_price.")
    if order.order_type is PaperOrderType.MARKET and (
        limit_price is not None or stop_price is not None
    ):
        raise ValueError("market orders do not permit limit_price or stop_price.")
    if order.order_type is PaperOrderType.STOP and (stop_price is None or limit_price is not None):
        raise ValueError("stop orders require only stop_price.")
    if order.order_type is PaperOrderType.STOP_LIMIT and (
        stop_price is None or limit_price is None
    ):
        raise ValueError("stop-limit orders require stop_price and limit_price.")

    client_order_id = client_order_id_for(order.idempotency_key)
    payload: dict[str, object] = {
        "symbol": symbol,
        "qty": str(order.quantity),
        "side": order.side.value,
        "type": order.order_type.value,
        "time_in_force": order.time_in_force.value,
        "client_order_id": client_order_id,
        "extended_hours": False,
    }
    if limit_price is not None:
        payload["limit_price"] = format(limit_price, "f")
    if stop_price is not None:
        payload["stop_price"] = format(stop_price, "f")
    return payload, client_order_id


@diagnostics.parsed_response
def _parse_order(payload: Any) -> AlpacaPaperOrder:
    if not isinstance(payload, dict):
        raise AlpacaPaperError("Alpaca Paper order response is invalid.")
    try:
        broker_order_id = _broker_order_id(payload["id"])
        client_order_id = _client_order_id(payload["client_order_id"])
        symbol = str(payload["symbol"]).strip().upper()
        quantity = _positive_decimal(payload["qty"], "qty")
        filled_quantity = _nonnegative_decimal(payload["filled_qty"], "filled_qty")
        side = PaperOrderSide(payload["side"])
        order_type = str(payload["type"])
        time_in_force = str(payload["time_in_force"])
        status = str(payload["status"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise AlpacaPaperError("Alpaca Paper order response is invalid.") from None
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise AlpacaPaperError("Alpaca Paper order response is invalid.")
    if filled_quantity > quantity or status not in _ORDER_STATUSES:
        raise AlpacaPaperError("Alpaca Paper order response is invalid.")
    if order_type not in _OBSERVED_ORDER_TYPES or time_in_force not in _OBSERVED_TIME_IN_FORCE:
        raise AlpacaPaperError("Alpaca Paper order response is invalid.")
    return AlpacaPaperOrder(
        broker_order_id=broker_order_id,
        client_order_id=client_order_id,
        symbol=symbol,
        quantity=quantity,
        filled_quantity=filled_quantity,
        side=side,
        order_type=order_type,
        time_in_force=time_in_force,
        status=status,
        limit_price=_optional_response_decimal(payload.get("limit_price")),
        stop_price=_optional_response_decimal(payload.get("stop_price")),
        submitted_at=_optional_string(payload.get("submitted_at")),
        filled_at=_optional_string(payload.get("filled_at")),
        canceled_at=_optional_string(payload.get("canceled_at")),
    )


@diagnostics.parsed_response
def _parse_account(payload: Any) -> AlpacaPaperAccount:
    if not isinstance(payload, dict):
        raise AlpacaPaperError("Alpaca Paper account response is invalid.")
    try:
        status = _bounded_nonempty_string(payload["status"], "status", maximum=64).upper()
        currency = _bounded_nonempty_string(payload["currency"], "currency", maximum=8).upper()
        trading_blocked = _strict_bool(payload["trading_blocked"])
        account_blocked = _strict_bool(payload["account_blocked"])
        trade_suspended_by_user = _strict_bool(payload["trade_suspended_by_user"])
        cash = _nonnegative_decimal(payload["cash"], "cash")
        equity = _nonnegative_decimal(payload["equity"], "equity")
        non_marginable_buying_power = _nonnegative_decimal(
            payload["non_marginable_buying_power"], "non_marginable_buying_power"
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise AlpacaPaperError("Alpaca Paper account response is invalid.") from None
    return AlpacaPaperAccount(
        status=status,
        currency=currency,
        trading_blocked=trading_blocked,
        account_blocked=account_blocked,
        trade_suspended_by_user=trade_suspended_by_user,
        cash=cash,
        equity=equity,
        non_marginable_buying_power=non_marginable_buying_power,
    )


@diagnostics.parsed_response
def _parse_position(payload: Any) -> AlpacaPaperPosition:
    if not isinstance(payload, dict):
        raise AlpacaPaperError("Alpaca Paper position response is invalid.")
    try:
        asset_id = _broker_order_id(payload["asset_id"])
        symbol = str(payload["symbol"]).strip().upper()
        quantity = _nonzero_decimal(payload["qty"], "qty")
        available_quantity = _finite_decimal(payload["qty_available"], "qty_available")
        side = AlpacaPositionSide(payload["side"])
        average_entry_price = _positive_decimal(payload["avg_entry_price"], "avg_entry_price")
        current_price = _positive_decimal(payload["current_price"], "current_price")
        market_value = _finite_decimal(payload["market_value"], "market_value")
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise AlpacaPaperError("Alpaca Paper position response is invalid.") from None
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise AlpacaPaperError("Alpaca Paper position response is invalid.")
    if abs(available_quantity) > abs(quantity):
        raise AlpacaPaperError("Alpaca Paper position response is invalid.")
    return AlpacaPaperPosition(
        asset_id=asset_id,
        symbol=symbol,
        quantity=quantity,
        available_quantity=available_quantity,
        side=side,
        average_entry_price=average_entry_price,
        current_price=current_price,
        market_value=market_value,
    )


@diagnostics.parsed_response
def _parse_fill(payload: Any) -> AlpacaPaperFill:
    if not isinstance(payload, dict):
        raise AlpacaPaperError("Alpaca Paper fill activity is invalid.")
    try:
        activity_id = _bounded_nonempty_string(payload["id"], "activity ID", maximum=256)
        broker_order_id = _broker_order_id(payload["order_id"])
        symbol = str(payload["symbol"]).strip().upper()
        side = PaperOrderSide(payload["side"])
        quantity = _positive_decimal(payload["qty"], "qty")
        price = _positive_decimal(payload["price"], "price")
        cumulative_quantity = _positive_decimal(payload["cum_qty"], "cum_qty")
        leaves_quantity = _nonnegative_decimal(payload["leaves_qty"], "leaves_qty")
        transaction_at = _rfc3339_timestamp(payload["transaction_time"])
        order_status = str(payload["order_status"]).strip().lower()
        activity_type = str(payload["activity_type"]).strip().upper()
        fill_type = str(payload["type"]).strip().lower()
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise AlpacaPaperError("Alpaca Paper fill activity is invalid.") from None
    if (
        not _SYMBOL_PATTERN.fullmatch(symbol)
        or order_status not in _ORDER_STATUSES
        or activity_type != "FILL"
        or fill_type not in {"fill", "partial_fill"}
        or cumulative_quantity < quantity
    ):
        raise AlpacaPaperError("Alpaca Paper fill activity is invalid.")
    return AlpacaPaperFill(
        activity_id=activity_id,
        broker_order_id=broker_order_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        cumulative_quantity=cumulative_quantity,
        leaves_quantity=leaves_quantity,
        transaction_at=transaction_at,
        order_status=order_status,
    )


_BROKER_ERROR_MESSAGE_MAX = 200
_SECRET_LIKE = re.compile(r"(?i)(apca|secret|key|token|authorization|bearer)")


def _broker_error_details(response: httpx.Response) -> tuple[str | None, str | None]:
    """Alpaca's error ``code`` and ``message`` only; bounded printable ASCII.

    The body is never stored whole. A message that mentions anything
    credential-like is dropped rather than redacted piecemeal.
    """
    try:
        payload = response.json()
    except (ValueError, UnicodeError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    raw_code = payload.get("code")
    code = (
        str(raw_code)
        if isinstance(raw_code, int | str) and not isinstance(raw_code, bool)
        and str(raw_code).isascii() and str(raw_code).isalnum() and len(str(raw_code)) <= 32
        else None
    )
    raw_message = payload.get("message")
    message: str | None = None
    if isinstance(raw_message, str):
        cleaned = "".join(
            character for character in raw_message if " " <= character <= "~"
        ).strip()[:_BROKER_ERROR_MESSAGE_MAX]
        if cleaned and not _SECRET_LIKE.search(cleaned):
            message = cleaned
    return code, message


@diagnostics.parsed_response
def _response_json(response: httpx.Response, action: str) -> Any:
    try:
        return response.json()
    except (ValueError, UnicodeError):
        raise AlpacaPaperError(f"Alpaca Paper {action} response is invalid.") from None


def _broker_order_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("broker order ID must be a UUID.")
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("broker order ID must be a UUID.") from None


def _client_order_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", value):
        raise ValueError("client order ID is invalid.")
    return value


def _positive_decimal(value: Any, field: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{field} must be positive.")
    return result


def _nonnegative_decimal(value: Any, field: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} must be non-negative.")
    return result


def _finite_decimal(value: Any, field: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"{field} must be finite.")
    return result


def _nonzero_decimal(value: Any, field: str) -> Decimal:
    result = _finite_decimal(value, field)
    if result == 0:
        raise ValueError(f"{field} must be non-zero.")
    return result


def _optional_positive_decimal(value: Any, field: str) -> Decimal | None:
    if value is None:
        return None
    return _positive_decimal(value, field)


def _optional_response_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return _positive_decimal(value, "price")
    except (ValueError, InvalidOperation):
        raise AlpacaPaperError("Alpaca Paper order response is invalid.") from None


def _optional_payload_decimal(value: object | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise AlpacaPaperError("Alpaca Paper order response is invalid.")
    return value


def _bounded_nonempty_string(value: Any, field: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{field} is invalid.")
    return value


def _strict_bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("account policy flag must be boolean.")
    return value


def _page_token(value: Any) -> str:
    return _bounded_nonempty_string(value, "page_token", maximum=256)


def _rfc3339_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("transaction_time is invalid.")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("transaction_time is invalid.") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("transaction_time is invalid.")
    return result
