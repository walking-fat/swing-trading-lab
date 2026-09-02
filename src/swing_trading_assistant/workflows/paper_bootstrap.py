"""Read-only Alpaca Paper checkpoint before any new Champion entry is claimed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperAccount,
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperPosition,
    PaperOrderSemanticIdentity,
    classify_order_status,
)

_OPEN_ORDER_LIMIT = 500
_RECENT_ORDER_LIMIT = 500
_RECENT_ORDER_LOOKBACK = timedelta(days=7)


class PaperBootstrapStatus(StrEnum):
    CLEAR = "CLEAR"
    MISMATCH = "MISMATCH"
    INCOMPLETE = "INCOMPLETE"


class PaperBootstrapBroker(Protocol):
    """Only the account-wide reads required for a zero-risk checkpoint."""

    def account(self) -> AlpacaPaperAccount: ...

    def list_positions(self) -> tuple[AlpacaPaperPosition, ...]: ...

    def list_orders(
        self,
        *,
        status: str = "open",
        limit: int = 100,
        direction: str = "desc",
        after: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
    ) -> tuple[AlpacaPaperOrder, ...]: ...


@dataclass(frozen=True, slots=True)
class PaperBootstrapSnapshot:
    observed_at: datetime
    account: AlpacaPaperAccount | None
    positions: tuple[AlpacaPaperPosition, ...]
    open_orders: tuple[AlpacaPaperOrder, ...]
    recent_orders: tuple[AlpacaPaperOrder, ...]
    account_read_complete: bool
    positions_read_complete: bool
    open_orders_read_complete: bool
    open_orders_page_complete: bool
    recent_orders_read_complete: bool
    recent_orders_page_complete: bool


@dataclass(frozen=True, slots=True)
class PaperBootstrapReport:
    status: PaperBootstrapStatus
    clean: bool
    complete: bool
    account_policy_eligible: bool
    discrepancy_codes: tuple[str, ...]
    snapshot: PaperBootstrapSnapshot


class PaperBootstrapWorkflow:
    """Prove an isolated Paper account has no positions, open, or recent orders."""

    def __init__(self, broker: PaperBootstrapBroker) -> None:
        self._broker = broker

    def inspect(
        self,
        *,
        observed_at: datetime,
        known_terminal_recent_orders: tuple[PaperOrderSemanticIdentity, ...] = (),
    ) -> PaperBootstrapReport:
        _require_aware(observed_at)
        known_client_ids = tuple(
            identity.client_order_id for identity in known_terminal_recent_orders
        )
        known_broker_ids = tuple(
            identity.broker_order_id for identity in known_terminal_recent_orders
        )
        if (
            len(known_client_ids) != len(set(known_client_ids))
            or len(known_broker_ids) != len(set(known_broker_ids))
            or any(not value for value in (*known_client_ids, *known_broker_ids))
        ):
            raise ValueError("Known terminal recent-order identities are invalid.")
        if any(
            classify_order_status(identity.status)
            not in {
                AlpacaOrderStatusClass.FILLED,
                AlpacaOrderStatusClass.TERMINAL_UNFILLED,
                AlpacaOrderStatusClass.REPLACED,
            }
            for identity in known_terminal_recent_orders
        ):
            raise ValueError("Known recent-order identity is not terminal.")
        codes: list[str] = []

        account: AlpacaPaperAccount | None = None
        account_complete = True
        try:
            account = self._broker.account()
        except AlpacaPaperError:
            account_complete = False
            codes.append("ACCOUNT_READ_FAILED")

        positions: tuple[AlpacaPaperPosition, ...] = ()
        positions_complete = True
        try:
            positions = self._broker.list_positions()
        except AlpacaPaperError:
            positions_complete = False
            codes.append("POSITION_READ_FAILED")

        open_orders: tuple[AlpacaPaperOrder, ...] = ()
        open_orders_complete = True
        try:
            open_orders = self._broker.list_orders(
                status="open", limit=_OPEN_ORDER_LIMIT, direction="asc"
            )
        except AlpacaPaperError:
            open_orders_complete = False
            codes.append("OPEN_ORDER_READ_FAILED")

        recent_orders: tuple[AlpacaPaperOrder, ...] = ()
        recent_orders_complete = True
        try:
            recent_orders = self._broker.list_orders(
                status="all",
                limit=_RECENT_ORDER_LIMIT,
                direction="asc",
                after=observed_at - _RECENT_ORDER_LOOKBACK,
            )
        except AlpacaPaperError:
            recent_orders_complete = False
            codes.append("RECENT_ORDER_READ_FAILED")

        open_page_complete = open_orders_complete and len(open_orders) < _OPEN_ORDER_LIMIT
        recent_page_complete = (
            recent_orders_complete and len(recent_orders) < _RECENT_ORDER_LIMIT
        )
        if open_orders_complete and not open_page_complete:
            codes.append("OPEN_ORDER_PAGE_INCOMPLETE")
        if recent_orders_complete and not recent_page_complete:
            codes.append("RECENT_ORDER_PAGE_INCOMPLETE")
        if positions_complete and positions:
            codes.append("PRE_ENTRY_POSITION_PRESENT")
        if open_orders_complete and open_orders:
            codes.append("PRE_ENTRY_OPEN_ORDER_PRESENT")
        if recent_orders_complete:
            known = {
                identity.client_order_id: identity
                for identity in known_terminal_recent_orders
            }
            observed_identities = tuple(
                PaperOrderSemanticIdentity.from_order(order) for order in recent_orders
            )
            observed = {
                identity.client_order_id: identity for identity in observed_identities
            }
            if len(observed) != len(observed_identities):
                codes.append("RECENT_ORDER_CLIENT_ID_DUPLICATE")
            terminal = {
                order.client_order_id
                for order in recent_orders
                if classify_order_status(order.status)
                in {
                    AlpacaOrderStatusClass.FILLED,
                    AlpacaOrderStatusClass.TERMINAL_UNFILLED,
                    AlpacaOrderStatusClass.REPLACED,
                }
            }
            if set(observed) != set(known) or terminal != set(observed):
                codes.append("PRE_ENTRY_RECENT_ORDER_PRESENT")
            elif any(observed[client_id] != identity for client_id, identity in known.items()):
                codes.append("PRE_ENTRY_RECENT_ORDER_IDENTITY_MISMATCH")

        account_eligible = _account_policy_eligible(account)
        if account is not None and not account_eligible:
            codes.append("BROKER_ACCOUNT_POLICY_INELIGIBLE")

        complete = (
            account_complete
            and positions_complete
            and open_orders_complete
            and open_page_complete
            and recent_orders_complete
            and recent_page_complete
        )
        unique_codes = tuple(dict.fromkeys(codes))
        clean = complete and not unique_codes and account_eligible
        status = (
            PaperBootstrapStatus.INCOMPLETE
            if not complete
            else PaperBootstrapStatus.CLEAR
            if clean
            else PaperBootstrapStatus.MISMATCH
        )
        return PaperBootstrapReport(
            status=status,
            clean=clean,
            complete=complete,
            account_policy_eligible=account_eligible,
            discrepancy_codes=unique_codes,
            snapshot=PaperBootstrapSnapshot(
                observed_at=observed_at,
                account=account,
                positions=positions,
                open_orders=open_orders,
                recent_orders=recent_orders,
                account_read_complete=account_complete,
                positions_read_complete=positions_complete,
                open_orders_read_complete=open_orders_complete,
                open_orders_page_complete=open_page_complete,
                recent_orders_read_complete=recent_orders_complete,
                recent_orders_page_complete=recent_page_complete,
            ),
        )


def _account_policy_eligible(account: AlpacaPaperAccount | None) -> bool:
    return bool(
        account is not None
        and account.status == "ACTIVE"
        and account.currency == "USD"
        and account.equity > 0
        and not account.trading_blocked
        and not account.account_blocked
        and not account.trade_suspended_by_user
    )


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware.")
