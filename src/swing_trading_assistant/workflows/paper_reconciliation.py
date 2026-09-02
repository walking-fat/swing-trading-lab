"""Read-only, broker-authoritative reconciliation for one Champion execution.

Only account, order, fill, and position reads are in this module's broker
protocol. The immutable result is intended for an append-only persistence
adapter; this workflow cannot submit, replace, cancel, or close anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperAccount,
    AlpacaPaperError,
    AlpacaPaperFill,
    AlpacaPaperOrder,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import PaperExecution
from swing_trading_assistant.planning import CHAMPION_PORTFOLIO, PaperTradePlan

_FILL_PAGE_SIZE = 100
_RECENT_ORDER_LIMIT = 500


class PaperReconciliationStatus(StrEnum):
    """Closed persistence vocabulary for one reconciliation attempt."""

    CLEAR = "CLEAR"
    DISCREPANCY = "DISCREPANCY"
    INCOMPLETE = "INCOMPLETE"


class PaperReconciliationBroker(Protocol):
    """The complete broker authority available to this read-only workflow."""

    def account(self) -> AlpacaPaperAccount: ...

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder: ...

    def list_orders(
        self,
        *,
        status: str = "open",
        limit: int = 100,
        direction: str = "desc",
        after: datetime | None = None,
        symbols: tuple[str, ...] | None = None,
    ) -> tuple[AlpacaPaperOrder, ...]: ...

    def list_positions(self) -> tuple[AlpacaPaperPosition, ...]: ...

    def list_fill_activities(
        self,
        *,
        broker_order_id: str | None = None,
        page_size: int = 100,
        direction: str = "desc",
        page_token: str | None = None,
    ) -> tuple[AlpacaPaperFill, ...]: ...


@dataclass(frozen=True, slots=True)
class ProtectiveOrderReconciliation:
    """One expected protective order and its complete observed fill page."""

    order: AlpacaPaperOrder
    fills: tuple[AlpacaPaperFill, ...]
    fills_page_complete: bool
    filled_quantity: int | None
    remaining_protective_quantity: int | None


@dataclass(frozen=True, slots=True)
class BrokerReconciliationSnapshot:
    """Validated broker observations without account identifiers or raw payloads."""

    observed_at: datetime
    account: AlpacaPaperAccount | None
    entry_order: AlpacaPaperOrder | None
    entry_fills: tuple[AlpacaPaperFill, ...]
    protective_orders: tuple[ProtectiveOrderReconciliation, ...]
    positions: tuple[AlpacaPaperPosition, ...]
    recent_orders: tuple[AlpacaPaperOrder, ...]
    entry_filled_quantity: int | None
    protective_filled_quantity: int | None
    expected_position_quantity: int | None
    broker_position_quantity: int | None
    open_protective_quantity: int | None
    broker_policy_eligible: bool
    cash_eligible: bool
    entry_fills_page_complete: bool
    protective_fill_pages_complete: bool
    recent_orders_page_complete: bool
    reads_complete: bool


@dataclass(frozen=True, slots=True)
class PaperReconciliationReport:
    """Fail-closed result: only CLEAR is eligible to authorize later work."""

    status: PaperReconciliationStatus
    clean: bool
    complete: bool
    discrepancy_codes: tuple[str, ...]
    snapshot: BrokerReconciliationSnapshot


class PaperReconciliationWorkflow:
    """Build a read-only snapshot of one execution against its Paper account."""

    def __init__(self, broker: PaperReconciliationBroker) -> None:
        self._broker = broker

    def reconcile(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        observed_at: datetime,
    ) -> PaperReconciliationReport:
        _require_aware(observed_at)
        local_codes = _local_scope_codes(plan, execution)
        if local_codes:
            return _empty_report(observed_at, local_codes)

        assert execution.broker_order_id is not None
        codes: list[str] = []
        reads_complete = True

        account: AlpacaPaperAccount | None = None
        try:
            account = self._broker.account()
        except AlpacaPaperError:
            reads_complete = False
            codes.append("ACCOUNT_READ_FAILED")

        entry_order: AlpacaPaperOrder | None = None
        try:
            entry_order = self._broker.get_order(execution.broker_order_id)
        except AlpacaPaperError:
            reads_complete = False
            codes.append("ENTRY_ORDER_READ_FAILED")

        entry_fills: tuple[AlpacaPaperFill, ...] = ()
        entry_fills_read = True
        try:
            entry_fills = self._broker.list_fill_activities(
                broker_order_id=execution.broker_order_id,
                page_size=_FILL_PAGE_SIZE,
                direction="asc",
            )
        except AlpacaPaperError:
            entry_fills_read = False
            reads_complete = False
            codes.append("ENTRY_FILL_ACTIVITY_READ_FAILED")

        positions: tuple[AlpacaPaperPosition, ...] = ()
        positions_read = True
        try:
            positions = self._broker.list_positions()
        except AlpacaPaperError:
            positions_read = False
            reads_complete = False
            codes.append("POSITION_READ_FAILED")

        recent_orders: tuple[AlpacaPaperOrder, ...] = ()
        recent_orders_read = True
        try:
            recent_orders = self._broker.list_orders(
                status="all",
                limit=_RECENT_ORDER_LIMIT,
                direction="asc",
                after=plan.valid_from - timedelta(minutes=1),
                symbols=(plan.symbol,),
            )
        except AlpacaPaperError:
            recent_orders_read = False
            reads_complete = False
            codes.append("RECENT_ORDER_READ_FAILED")

        entry_fills_page_complete = (
            entry_fills_read and len(entry_fills) < _FILL_PAGE_SIZE
        )
        recent_orders_page_complete = (
            recent_orders_read and len(recent_orders) < _RECENT_ORDER_LIMIT
        )
        if entry_fills_read and not entry_fills_page_complete:
            codes.append("ENTRY_FILL_PAGE_INCOMPLETE")
        if recent_orders_read and not recent_orders_page_complete:
            codes.append("RECENT_ORDER_PAGE_INCOMPLETE")

        entry_filled: int | None = None
        expected_protection: dict[str, int] = {}
        if entry_order is not None:
            entry_quantity, observed_entry_filled = _validate_entry(
                plan, execution, entry_order, codes
            )
            if (
                entry_quantity is not None
                and observed_entry_filled is not None
                and entry_fills_read
            ):
                entry_filled, _ = _validate_fill_sequence(
                    plan=plan,
                    broker_order_id=execution.broker_order_id,
                    order_quantity=entry_quantity,
                    observed_filled=observed_entry_filled,
                    expected_side=PaperOrderSide.BUY,
                    fills=entry_fills,
                    code_prefix="ENTRY",
                    codes=codes,
                )
                if entry_filled is not None:
                    expected_protection = _expected_protection_ids(
                        execution.client_order_id, entry_fills
                    )

        protective_order_rows: tuple[AlpacaPaperOrder, ...] = ()
        if recent_orders_read:
            protective_order_rows = _validate_recent_orders(
                execution,
                entry_order,
                recent_orders,
                expected_protection,
                codes,
            )

        protective_snapshots: list[ProtectiveOrderReconciliation] = []
        protective_filled_total = 0
        open_protective_total = 0
        protective_valid = True
        protective_pages_complete = recent_orders_read
        for order in protective_order_rows:
            expected_quantity = expected_protection[order.client_order_id]
            quantity = _validate_protective_order(plan, order, expected_quantity, codes)
            stop_fills: tuple[AlpacaPaperFill, ...] = ()
            stop_fills_read = True
            try:
                stop_fills = self._broker.list_fill_activities(
                    broker_order_id=order.broker_order_id,
                    page_size=_FILL_PAGE_SIZE,
                    direction="asc",
                )
            except AlpacaPaperError:
                stop_fills_read = False
                reads_complete = False
                protective_valid = False
                codes.append("PROTECTIVE_FILL_ACTIVITY_READ_FAILED")
            page_complete = stop_fills_read and len(stop_fills) < _FILL_PAGE_SIZE
            protective_pages_complete = protective_pages_complete and page_complete
            if stop_fills_read and not page_complete:
                codes.append("PROTECTIVE_FILL_PAGE_INCOMPLETE")

            stop_filled: int | None = None
            remaining: int | None = None
            if quantity is not None and stop_fills_read:
                observed_filled = _whole_quantity(order.filled_quantity, allow_zero=True)
                if observed_filled is None:
                    codes.append("PROTECTIVE_FILLED_QUANTITY_NOT_WHOLE")
                else:
                    stop_filled, _ = _validate_fill_sequence(
                        plan=plan,
                        broker_order_id=order.broker_order_id,
                        order_quantity=quantity,
                        observed_filled=observed_filled,
                        expected_side=PaperOrderSide.SELL,
                        fills=stop_fills,
                        code_prefix="PROTECTIVE",
                        codes=codes,
                    )
                    if stop_filled is not None:
                        protective_filled_total += stop_filled
                        status_class = classify_order_status(order.status)
                        if status_class in {
                            AlpacaOrderStatusClass.WORKING,
                            AlpacaOrderStatusClass.PARTIALLY_FILLED,
                        }:
                            remaining = quantity - stop_filled
                            open_protective_total += remaining
                        elif status_class is AlpacaOrderStatusClass.FILLED:
                            remaining = 0
                        else:
                            codes.append("PROTECTIVE_STATUS_REQUIRES_REVIEW")
                            protective_valid = False
            if quantity is None or stop_filled is None:
                protective_valid = False
            protective_snapshots.append(
                ProtectiveOrderReconciliation(
                    order=order,
                    fills=stop_fills,
                    fills_page_complete=page_complete,
                    filled_quantity=stop_filled,
                    remaining_protective_quantity=remaining,
                )
            )

        if set(expected_protection) != {
            order.client_order_id for order in protective_order_rows
        }:
            protective_valid = False

        broker_position = _validate_positions(plan, positions, codes) if positions_read else None
        expected_position: int | None = None
        protective_filled: int | None = None
        open_protective: int | None = None
        if entry_filled is not None and protective_valid:
            protective_filled = protective_filled_total
            open_protective = open_protective_total
            expected_position = entry_filled - protective_filled
            if expected_position < 0:
                codes.append("PROTECTIVE_FILLS_EXCEED_ENTRY_FILLS")
                expected_position = None

        if entry_filled is not None and entry_filled != execution.filled_quantity:
            codes.append("LOCAL_BROKER_FILL_MISMATCH")
        if expected_position is not None and broker_position is not None:
            if expected_position != broker_position:
                codes.append("POSITION_FILL_MISMATCH")
            if open_protective is not None:
                if open_protective < broker_position:
                    codes.append("UNPROTECTED_POSITION")
                elif open_protective > broker_position:
                    codes.append("PROTECTION_EXCEEDS_POSITION")

        broker_policy_eligible, cash_eligible = _account_gate_values(plan, account, codes)
        complete = (
            reads_complete
            and entry_fills_page_complete
            and recent_orders_page_complete
            and protective_pages_complete
        )
        snapshot = BrokerReconciliationSnapshot(
            observed_at=observed_at,
            account=account,
            entry_order=entry_order,
            entry_fills=entry_fills,
            protective_orders=tuple(protective_snapshots),
            positions=positions,
            recent_orders=recent_orders,
            entry_filled_quantity=entry_filled,
            protective_filled_quantity=protective_filled,
            expected_position_quantity=expected_position,
            broker_position_quantity=broker_position,
            open_protective_quantity=open_protective,
            broker_policy_eligible=broker_policy_eligible,
            cash_eligible=cash_eligible,
            entry_fills_page_complete=entry_fills_page_complete,
            protective_fill_pages_complete=protective_pages_complete,
            recent_orders_page_complete=recent_orders_page_complete,
            reads_complete=reads_complete,
        )
        return _report(snapshot, codes, complete=complete)


def _local_scope_codes(plan: PaperTradePlan, execution: PaperExecution) -> list[str]:
    codes: list[str] = []
    if plan.portfolio != CHAMPION_PORTFOLIO:
        codes.append("NON_CHAMPION_PLAN")
    if execution.setup_key != plan.setup_key:
        codes.append("LOCAL_SETUP_KEY_MISMATCH")
    if execution.plan_decision_hash != plan.decision_hash:
        codes.append("LOCAL_PLAN_HASH_MISMATCH")
    if execution.requested_quantity != plan.quantity:
        codes.append("LOCAL_REQUESTED_QUANTITY_MISMATCH")
    if execution.client_order_id != client_order_id_for(f"paper-entry:{plan.decision_hash}"):
        codes.append("LOCAL_CLIENT_ORDER_ID_MISMATCH")
    if not execution.submission_requested:
        codes.append("LOCAL_SUBMISSION_NOT_REQUESTED")
    if execution.broker_order_id is None:
        codes.append("LOCAL_BROKER_ORDER_ID_MISSING")
    return codes


def _validate_entry(
    plan: PaperTradePlan,
    execution: PaperExecution,
    order: AlpacaPaperOrder,
    codes: list[str],
) -> tuple[int | None, int | None]:
    if order.broker_order_id != execution.broker_order_id:
        codes.append("ENTRY_BROKER_ORDER_ID_MISMATCH")
    if order.client_order_id != execution.client_order_id:
        codes.append("ENTRY_CLIENT_ORDER_ID_MISMATCH")
    if order.symbol != plan.symbol:
        codes.append("ENTRY_SYMBOL_MISMATCH")
    if order.side is not PaperOrderSide.BUY:
        codes.append("ENTRY_SIDE_MISMATCH")
    if order.order_type != PaperOrderType.LIMIT.value:
        codes.append("ENTRY_ORDER_TYPE_MISMATCH")
    if order.time_in_force != PaperTimeInForce.DAY.value:
        codes.append("ENTRY_TIME_IN_FORCE_MISMATCH")
    if order.limit_price != plan.maximum_entry:
        codes.append("ENTRY_LIMIT_PRICE_MISMATCH")
    if order.stop_price is not None:
        codes.append("ENTRY_ATTACHED_STOP_UNEXPECTED")

    quantity = _whole_quantity(order.quantity)
    filled = _whole_quantity(order.filled_quantity, allow_zero=True)
    if quantity is None:
        codes.append("ENTRY_QUANTITY_NOT_WHOLE")
    elif quantity != execution.requested_quantity:
        codes.append("ENTRY_REQUESTED_QUANTITY_MISMATCH")
    if filled is None:
        codes.append("ENTRY_FILLED_QUANTITY_NOT_WHOLE")

    status_class = classify_order_status(order.status)
    if status_class in {
        AlpacaOrderStatusClass.REPLACE_PENDING,
        AlpacaOrderStatusClass.REPLACED,
        AlpacaOrderStatusClass.SPECIAL_REVIEW,
    }:
        codes.append("ENTRY_STATUS_REQUIRES_REVIEW")
    if quantity is not None and filled is not None:
        valid_shape = {
            AlpacaOrderStatusClass.WORKING: filled == 0,
            AlpacaOrderStatusClass.PARTIALLY_FILLED: 0 < filled < quantity,
            AlpacaOrderStatusClass.FILLED: filled == quantity,
            AlpacaOrderStatusClass.CANCEL_PENDING: filled < quantity,
            AlpacaOrderStatusClass.TERMINAL_UNFILLED: filled < quantity,
            AlpacaOrderStatusClass.REPLACE_PENDING: False,
            AlpacaOrderStatusClass.REPLACED: False,
            AlpacaOrderStatusClass.SPECIAL_REVIEW: False,
        }[status_class]
        if not valid_shape:
            codes.append("ENTRY_STATUS_FILL_MISMATCH")
    return quantity, filled


def _validate_fill_sequence(
    *,
    plan: PaperTradePlan,
    broker_order_id: str,
    order_quantity: int,
    observed_filled: int,
    expected_side: PaperOrderSide,
    fills: tuple[AlpacaPaperFill, ...],
    code_prefix: str,
    codes: list[str],
) -> tuple[int | None, tuple[int, ...]]:
    previous_at: datetime | None = None
    cumulative = 0
    cumulative_steps: list[int] = []
    activity_ids: set[str] = set()
    valid = True
    for fill in fills:
        fill_quantity = _whole_quantity(fill.quantity)
        fill_cumulative = _whole_quantity(fill.cumulative_quantity)
        leaves = _whole_quantity(fill.leaves_quantity, allow_zero=True)
        if fill.activity_id in activity_ids:
            codes.append(f"{code_prefix}_DUPLICATE_FILL_ACTIVITY")
            valid = False
        activity_ids.add(fill.activity_id)
        if fill.broker_order_id != broker_order_id:
            codes.append(f"{code_prefix}_FILL_ORDER_ID_MISMATCH")
            valid = False
        if fill.symbol != plan.symbol:
            codes.append(f"{code_prefix}_FILL_SYMBOL_MISMATCH")
            valid = False
        if fill.side is not expected_side:
            codes.append(f"{code_prefix}_FILL_SIDE_MISMATCH")
            valid = False
        if previous_at is not None and fill.transaction_at < previous_at:
            codes.append(f"{code_prefix}_FILL_ACTIVITY_OUT_OF_ORDER")
            valid = False
        previous_at = fill.transaction_at
        if fill_quantity is None or fill_cumulative is None or leaves is None:
            codes.append(f"{code_prefix}_FILL_QUANTITY_NOT_WHOLE")
            valid = False
            continue
        cumulative += fill_quantity
        cumulative_steps.append(fill_cumulative)
        if fill_cumulative != cumulative:
            codes.append(f"{code_prefix}_FILL_CUMULATIVE_SEQUENCE_MISMATCH")
            valid = False
        if fill_cumulative + leaves != order_quantity:
            codes.append(f"{code_prefix}_FILL_LEAVES_SEQUENCE_MISMATCH")
            valid = False
        status_class = classify_order_status(fill.order_status)
        if status_class not in {
            AlpacaOrderStatusClass.PARTIALLY_FILLED,
            AlpacaOrderStatusClass.FILLED,
        }:
            codes.append(f"{code_prefix}_FILL_STATUS_REQUIRES_REVIEW")
            valid = False
    if cumulative != observed_filled:
        codes.append(f"{code_prefix}_FILL_TOTAL_MISMATCH")
        valid = False
    return (cumulative if valid else None), tuple(cumulative_steps)


def _expected_protection_ids(
    entry_client_order_id: str,
    fills: tuple[AlpacaPaperFill, ...],
) -> dict[str, int]:
    return {
        client_order_id_for(
            f"protect:{entry_client_order_id}:{int(fill.cumulative_quantity)}"
        ): int(fill.quantity)
        for fill in fills
    }


def _validate_recent_orders(
    execution: PaperExecution,
    entry_order: AlpacaPaperOrder | None,
    recent_orders: tuple[AlpacaPaperOrder, ...],
    expected_protection: dict[str, int],
    codes: list[str],
) -> tuple[AlpacaPaperOrder, ...]:
    entry_rows = [
        order for order in recent_orders if order.broker_order_id == execution.broker_order_id
    ]
    if len(entry_rows) != 1:
        codes.append("RECENT_ENTRY_ORDER_CARDINALITY_MISMATCH")
    elif entry_order is not None and entry_rows[0] != entry_order:
        codes.append("ENTRY_RECENT_SNAPSHOT_MISMATCH")

    protective: dict[str, AlpacaPaperOrder] = {}
    for order in recent_orders:
        if order.broker_order_id == execution.broker_order_id:
            continue
        if order.client_order_id not in expected_protection:
            codes.append("UNKNOWN_RECENT_ORDER")
            continue
        if order.client_order_id in protective:
            codes.append("DUPLICATE_PROTECTIVE_ORDER")
            continue
        protective[order.client_order_id] = order
    for client_order_id in expected_protection:
        if client_order_id not in protective:
            codes.append("EXPECTED_PROTECTIVE_ORDER_MISSING")
    return tuple(protective.values())


def _validate_protective_order(
    plan: PaperTradePlan,
    order: AlpacaPaperOrder,
    expected_quantity: int,
    codes: list[str],
) -> int | None:
    quantity = _whole_quantity(order.quantity)
    filled = _whole_quantity(order.filled_quantity, allow_zero=True)
    if (
        order.symbol != plan.symbol
        or order.side is not PaperOrderSide.SELL
        or order.order_type != PaperOrderType.STOP.value
        or order.time_in_force != PaperTimeInForce.GTC.value
        or order.stop_price != plan.initial_stop
        or order.limit_price is not None
        or quantity != expected_quantity
        or filled is None
        or quantity is None
        or filled > quantity
    ):
        codes.append("PROTECTIVE_ORDER_MISMATCH")
        return None
    status_class = classify_order_status(order.status)
    valid_shape = {
        AlpacaOrderStatusClass.WORKING: filled == 0,
        AlpacaOrderStatusClass.PARTIALLY_FILLED: 0 < filled < quantity,
        AlpacaOrderStatusClass.FILLED: filled == quantity,
        AlpacaOrderStatusClass.CANCEL_PENDING: False,
        AlpacaOrderStatusClass.TERMINAL_UNFILLED: False,
        AlpacaOrderStatusClass.REPLACE_PENDING: False,
        AlpacaOrderStatusClass.REPLACED: False,
        AlpacaOrderStatusClass.SPECIAL_REVIEW: False,
    }[status_class]
    if not valid_shape:
        codes.append("PROTECTIVE_STATUS_REQUIRES_REVIEW")
        return None
    return quantity


def _validate_positions(
    plan: PaperTradePlan,
    positions: tuple[AlpacaPaperPosition, ...],
    codes: list[str],
) -> int | None:
    matched = [position for position in positions if position.symbol == plan.symbol]
    if len(matched) > 1:
        codes.append("DUPLICATE_SYMBOL_POSITION")
        return None
    for position in positions:
        if position.symbol != plan.symbol:
            codes.append("UNKNOWN_POSITION")
    if not matched:
        return 0
    position = matched[0]
    quantity = _whole_quantity(position.quantity)
    available = _whole_quantity(position.available_quantity, allow_zero=True)
    if position.side is not AlpacaPositionSide.LONG or quantity is None:
        codes.append("POSITION_NOT_WHOLE_LONG")
        return None
    if available is None or available > quantity:
        codes.append("POSITION_AVAILABLE_QUANTITY_INVALID")
    return quantity


def _account_gate_values(
    plan: PaperTradePlan,
    account: AlpacaPaperAccount | None,
    codes: list[str],
) -> tuple[bool, bool]:
    if account is None:
        return False, False
    policy_eligible = (
        account.status == "ACTIVE"
        and account.currency == "USD"
        and not account.trading_blocked
        and not account.account_blocked
        and not account.trade_suspended_by_user
    )
    if not policy_eligible:
        codes.append("BROKER_ACCOUNT_POLICY_INELIGIBLE")
    cash_eligible = (
        account.equity > 0
        and account.cash >= plan.maximum_notional
        and account.non_marginable_buying_power >= plan.maximum_notional
    )
    return policy_eligible, cash_eligible


def _whole_quantity(value: Decimal, *, allow_zero: bool = False) -> int | None:
    if not value.is_finite() or value != value.to_integral_value():
        return None
    result = int(value)
    if result < 0 or (result == 0 and not allow_zero):
        return None
    return result


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware.")


def _empty_report(observed_at: datetime, codes: list[str]) -> PaperReconciliationReport:
    snapshot = BrokerReconciliationSnapshot(
        observed_at=observed_at,
        account=None,
        entry_order=None,
        entry_fills=(),
        protective_orders=(),
        positions=(),
        recent_orders=(),
        entry_filled_quantity=None,
        protective_filled_quantity=None,
        expected_position_quantity=None,
        broker_position_quantity=None,
        open_protective_quantity=None,
        broker_policy_eligible=False,
        cash_eligible=False,
        entry_fills_page_complete=False,
        protective_fill_pages_complete=False,
        recent_orders_page_complete=False,
        reads_complete=False,
    )
    return _report(snapshot, codes, complete=False)


def _report(
    snapshot: BrokerReconciliationSnapshot,
    codes: list[str],
    *,
    complete: bool,
) -> PaperReconciliationReport:
    unique_codes = tuple(dict.fromkeys(codes))
    clean = complete and not unique_codes
    status = (
        PaperReconciliationStatus.INCOMPLETE
        if not complete
        else PaperReconciliationStatus.CLEAR
        if clean
        else PaperReconciliationStatus.DISCREPANCY
    )
    return PaperReconciliationReport(status, clean, complete, unique_codes, snapshot)
