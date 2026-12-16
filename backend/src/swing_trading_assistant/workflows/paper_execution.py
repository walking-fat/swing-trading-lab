"""Journal-first application orchestration for Alpaca Paper execution."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    MAX_PROTECTION_RECOVERY_ATTEMPTS,
    ActivationObservation,
    BrokerOrderObservation,
    BrokerOrderStatus,
    CommandKind,
    EligibilityOutcome,
    EligibilityReview,
    ExecutionApproval,
    ExecutionCommand,
    ExecutionReviewReport,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    ReconciliationReport,
    Transition,
    apply_broker_observation,
    broker_status_is_terminal,
    build_review_report,
    check_plan_eligibility,
    confirm_protection,
    mark_submission_rejected,
    mark_submission_uncertain,
    new_paper_execution,
    protection_recovery_idempotency_key,
    quarantine_execution,
    request_submission,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot

# PS-091: after an entry ACK that is still working, re-read it a few times in
# the same cycle so a quick fill gets its initial GTC stop within seconds rather
# than after the next cycle's exit supervision. Read-only; 2026-09/10 Paper fills
# landed 0.5-3.3 s after submission, so 6 reads 0.75 s apart (4.5 s) cover them.
ENTRY_FILL_OBSERVATION_READS = 6
ENTRY_FILL_OBSERVATION_PAUSE_SECONDS = 0.75

# PS-101: quarantine codes after which a terminal, still-unprotected entry may
# get its bounded recovery stop. Identity, fill-regression or mapping codes are
# not here: the entry binding itself is then untrusted and stays hands-off.
PROTECTION_RECOVERABLE_QUARANTINE_CODES = frozenset({
    "PROTECTIVE_SUBMISSION_REJECTED",
    "PROTECTIVE_SUBMISSION_UNRESOLVED",
    "TERMINAL_STATE_REGRESSION",
    "FILL_INCREASED_WHILE_RISK_FROZEN",
    "TERMINAL_FILL_INCREASE_REQUIRES_PROTECTION",
})
_OPEN_ORDER_READ_LIMIT = 500

# PS-107: a prepared entry reservation that never crossed SENT is dispatched by
# recovery only while it is young (a crash between prepare and SENT). Older
# reservations, or those whose plan expired or whose dispatch-time recheck
# failed, are abandoned before any broker HTTP (absence confirmed by a
# client-order-id lookup) instead of being submitted late or left pending.
UNSENT_ENTRY_RESERVATION_MAX_AGE = timedelta(minutes=5)
UNSENT_ENTRY_ABANDON_REASONS = frozenset({
    "PLAN_EXPIRED",
    "UNSENT_RESERVATION_STALE",
    "DISPATCH_OBSERVATION_STALE",
    "DISPATCH_REVALIDATION_CANCELED",
    # W-47 A4a: the latest Champion Paper authority carries the CP1-4 kill code.
    "ENTRY_AUTHORITY_KILLED",
})
ENTRY_AUTHORITY_KILLED = "ENTRY_AUTHORITY_KILLED"


class EntryAuthorityKilledBeforeSent(Exception):
    """W-47 A4a: an ENTRY reservation may not cross SENT under a killed authority.

    Raised by the journal under the portfolio lock and then the attempt lock, with
    nothing written. The dispatch path abandons through PS-107 instead.
    """


class BrokerOrderMappingError(ValueError):
    """A broker observation cannot safely enter the execution domain."""


class DispatchOutcome(StrEnum):
    ACKNOWLEDGED = "ACKNOWLEDGED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    LOOKUP_ACKNOWLEDGED = "LOOKUP_ACKNOWLEDGED"
    LOOKUP_UNRESOLVED = "LOOKUP_UNRESOLVED"


@dataclass(frozen=True, slots=True)
class JournaledDispatch:
    """A command whose intent, outbox row, and attempt are already durable."""

    dispatch_id: str
    command: ExecutionCommand
    should_dispatch: bool
    intent_persisted: bool
    outbox_persisted: bool
    attempt_persisted: bool
    requires_lookup: bool = False
    # When the durable attempt was prepared (recovery only); None if unknown.
    prepared_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.dispatch_id:
            raise ValueError("dispatch_id must not be empty.")
        if self.should_dispatch and not (
            self.intent_persisted and self.outbox_persisted and self.attempt_persisted
        ):
            raise ValueError(
                "A broker command cannot dispatch before intent, outbox, and attempt persist."
            )
        if self.should_dispatch and self.requires_lookup:
            raise ValueError("A dispatch cannot be both new and lookup-only.")
        if self.requires_lookup and not (
            self.intent_persisted and self.outbox_persisted and self.attempt_persisted
        ):
            raise ValueError("A lookup-only dispatch must be fully durable.")


@dataclass(frozen=True, slots=True)
class RejectedProtectiveStop:
    """PS-102: a refused entry-side stop whose intent never left SUBMITTING."""

    order_intent_id: str
    attempt_id: str
    client_order_id: str


class RejectedProtectiveStopOutcome(StrEnum):
    RESOLVED = "RESOLVED"
    ORDER_FOUND = "ORDER_FOUND"
    LOOKUP_UNRESOLVED = "LOOKUP_UNRESOLVED"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"


@dataclass(frozen=True, slots=True)
class RejectedProtectiveStopResolution:
    broker_calls: int = 0
    resolved: tuple[str, ...] = ()
    left_unresolved: tuple[str, ...] = ()


class RejectedProtectiveStopJournal(Protocol):
    def list_unresolved_rejected_protective_stops(
        self, *, limit: int
    ) -> tuple[RejectedProtectiveStop, ...]: ...

    def resolve_rejected_protective_stop(
        self, *, stop: RejectedProtectiveStop, looked_up_at: datetime, recorded_at: datetime
    ) -> bool: ...

    def record_rejected_protective_stop_unresolved(
        self,
        *,
        stop: RejectedProtectiveStop,
        outcome: RejectedProtectiveStopOutcome,
        recorded_at: datetime,
    ) -> None: ...


class ClientOrderLookupBroker(Protocol):
    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder: ...


@dataclass(frozen=True, slots=True)
class PaperExecutionWorkflowResult:
    execution: PaperExecution
    eligibility: EligibilityReview
    reconciliation: ReconciliationReport
    review: ExecutionReviewReport
    broker_calls: int
    entry_submission_attempted: bool = False
    protection_recovery_codes: tuple[str, ...] = ()


class PaperExecutionJournal(Protocol):
    """Transaction boundary for durable command preparation and observations.

    Preparing an entry atomically stores its intent, outbox command, and attempt.
    Journaled transitions atomically store the state and every follow-up command.
    Returned dispatches are used only after those methods have committed.
    """

    def prepare_entry_submission(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        command: ExecutionCommand,
        prepared_at: datetime,
    ) -> JournaledDispatch: ...

    def journal_transition(
        self,
        *,
        plan: PaperTradePlan,
        transition: Transition,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
    ) -> tuple[JournaledDispatch, ...]: ...

    def record_dispatch_outcome(
        self,
        *,
        dispatch_id: str,
        outcome: DispatchOutcome,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
        rejection: Mapping[str, object] | None = None,
    ) -> None: ...

    def prepare_protection_recovery(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        quantity: int,
        prepared_at: datetime,
    ) -> JournaledDispatch | None:
        """PS-101: journal or resume one bounded recovery stop; None when spent."""
        ...

    def record_protection_recovery_blocked(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> None: ...

    def mark_dispatch_sent(self, *, dispatch_id: str, sent_at: datetime) -> bool:
        """Commit the no-replay boundary before a broker-mutating HTTP call."""
        ...

    def abandon_unsent_entry_dispatch(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch_id: str,
        observed_at: datetime,
        reason_code: str,
    ) -> bool:
        """PS-107: terminally retire a verified entry reservation that never crossed SENT.

        True when abandoned (or already abandoned); false when an attempt event
        exists (SENT or later), in which case the dispatch stays lookup-only.
        """
        ...

    def entry_authority_killed(self) -> bool:
        """W-47: the latest Champion Paper activation row carries the kill code."""
        ...

    def reconciliation_report(
        self, *, plan: PaperTradePlan, execution: PaperExecution
    ) -> ReconciliationReport: ...

    def record_review(
        self, *, report: ExecutionReviewReport, recorded_at: datetime
    ) -> None: ...


class ActivationQuoteSource(Protocol):
    def activation_snapshot(self, symbol: str) -> AlpacaActivationSnapshot: ...


class PaperBroker(Protocol):
    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder: ...

    def cancel_order(self, broker_order_id: str) -> None: ...

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder: ...

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder: ...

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


def activation_observation_from_alpaca(
    snapshot: AlpacaActivationSnapshot,
    *,
    observed_at: datetime,
    regular_session_open: bool,
) -> ActivationObservation:
    return ActivationObservation(
        source="ALPACA_MARKET_DATA",
        symbol=snapshot.symbol,
        feed=snapshot.feed,
        observed_at=observed_at,
        last_trade=snapshot.last_trade,
        bid=snapshot.bid,
        ask=snapshot.ask,
        last_trade_at=snapshot.trade_at,
        quote_at=snapshot.quote_at,
        regular_session_open=regular_session_open,
        quote_conditions=snapshot.quote_conditions,
        trade_conditions=snapshot.trade_conditions,
    )


def broker_observation_from_alpaca(
    order: AlpacaPaperOrder,
    *,
    observed_at: datetime,
) -> BrokerOrderObservation:
    """Map only supported, whole-share, bounded entry observations."""
    quantity = _whole_quantity(order.quantity, "order quantity")
    filled = _whole_quantity(order.filled_quantity, "filled quantity", allow_zero=True)
    if order.side is not PaperOrderSide.BUY:
        raise BrokerOrderMappingError("Entry observation side is not BUY.")
    if order.order_type != PaperOrderType.LIMIT.value:
        raise BrokerOrderMappingError("Entry observation is not a limit order.")
    if order.time_in_force != PaperTimeInForce.DAY.value:
        raise BrokerOrderMappingError("Entry observation is not DAY time-in-force.")
    if order.limit_price is None:
        raise BrokerOrderMappingError("Entry observation is missing its limit price.")

    normalized_status = order.status.strip().lower()
    status_class = classify_order_status(normalized_status)
    if status_class is AlpacaOrderStatusClass.WORKING:
        status = (
            BrokerOrderStatus.ACCEPTED
            if normalized_status in {"accepted", "accepted_for_bidding"}
            else BrokerOrderStatus.NEW
        )
    elif status_class is AlpacaOrderStatusClass.PARTIALLY_FILLED:
        status = BrokerOrderStatus.PARTIALLY_FILLED
    elif status_class is AlpacaOrderStatusClass.FILLED:
        status = BrokerOrderStatus.FILLED
    elif status_class is AlpacaOrderStatusClass.CANCEL_PENDING:
        status = BrokerOrderStatus.CANCEL_PENDING
    elif status_class is AlpacaOrderStatusClass.TERMINAL_UNFILLED:
        terminal_status = {
            "canceled": BrokerOrderStatus.CANCELED,
            "expired": BrokerOrderStatus.EXPIRED,
            "rejected": BrokerOrderStatus.REJECTED,
        }
        status = terminal_status[normalized_status]
    else:
        raise BrokerOrderMappingError("Alpaca order status requires review and reconciliation.")

    return BrokerOrderObservation(
        broker_order_id=order.broker_order_id,
        client_order_id=order.client_order_id,
        symbol=order.symbol,
        side="BUY",
        requested_quantity=quantity,
        limit_price=order.limit_price,
        status=status,
        cumulative_filled_quantity=filled,
        observed_at=observed_at,
    )


def _whole_quantity(value: Decimal, name: str, *, allow_zero: bool = False) -> int:
    if not value.is_finite() or value != value.to_integral_value():
        raise BrokerOrderMappingError(f"Alpaca {name} must be a whole-share quantity.")
    result = int(value)
    if result < 0 or (result == 0 and not allow_zero):
        raise BrokerOrderMappingError(f"Alpaca {name} is outside its valid range.")
    return result


def _entry_recovery_dispatch_matches(
    plan: PaperTradePlan,
    execution: PaperExecution,
    dispatch: JournaledDispatch,
) -> bool:
    command = dispatch.command
    if not execution.submission_requested or not (
        dispatch.should_dispatch or dispatch.requires_lookup
    ):
        return False
    if command.kind is CommandKind.SUBMIT_ENTRY:
        return bool(
            (dispatch.requires_lookup or (
                execution.state is PaperExecutionState.SUBMISSION_PENDING
                and execution.broker_order_id is None and execution.filled_quantity == 0
            ))
            and command.idempotency_key == f"paper-entry:{plan.decision_hash}"
            and command.quantity == plan.quantity == execution.requested_quantity
            and command.maximum_limit_price == plan.maximum_entry
            and command.broker_order_id is None
            and command.order_type == "LIMIT"
            and command.time_in_force == "DAY"
            and command.order_class is None
            and command.protective_stop_price is None
            and command.lookup_client_order_id is None
        )
    if command.kind is CommandKind.ENSURE_PROTECTIVE_STOP:
        return bool(
            execution.broker_order_id is not None
            and command.idempotency_key.startswith(
                f"protect:{execution.client_order_id}:"
            )
            and command.quantity <= execution.filled_quantity
            - execution.protected_quantity
            and command.maximum_limit_price is None
            and command.broker_order_id == execution.broker_order_id
            and command.order_type == "STOP_MARKET"
            and command.time_in_force == "GTC"
            and command.order_class is None
            and command.protective_stop_price == plan.initial_stop
            and command.lookup_client_order_id is None
        )
    if command.kind is CommandKind.CANCEL_ENTRY_REMAINDER:
        return bool(
            execution.broker_order_id is not None
            and command.idempotency_key.startswith(
                f"cancel:{execution.client_order_id}:"
            )
            and command.quantity <= execution.requested_quantity
            and command.maximum_limit_price is None
            and command.broker_order_id == execution.broker_order_id
            and command.order_type is None
            and command.time_in_force is None
            and command.order_class is None
            and command.protective_stop_price is None
            and command.lookup_client_order_id is None
        )
    if command.kind is CommandKind.RECONCILE:
        return bool(
            command.idempotency_key == f"reconcile:{execution.client_order_id}"
            and command.quantity <= execution.requested_quantity
            and command.maximum_limit_price is None
            and command.broker_order_id is None
            and command.order_type is None
            and command.time_in_force is None
            and command.order_class is None
            and command.protective_stop_price is None
            and command.lookup_client_order_id == execution.client_order_id
        )
    return False


def _entry_lookup_reconcile_pair(
    execution: PaperExecution,
    dispatches: tuple[JournaledDispatch, ...],
) -> JournaledDispatch | None:
    """W-47 B1: the RECONCILE of the one recoverable entry pair, else None.

    A SENT entry whose lookup failed records UNKNOWN and journals a RECONCILE;
    if that lookup fails too, both stay outstanding. Only exactly this pair is
    recognised: one lookup-only SUBMIT_ENTRY plus one RECONCILE, for the same
    client-order identity, on an execution still SUBMISSION_UNCERTAIN with no
    broker order. Each dispatch must already have passed the individual
    validation. Every other combination with an entry dispatch stays refused.
    """
    if len(dispatches) != 2:
        return None
    entries = [d for d in dispatches if d.command.kind is CommandKind.SUBMIT_ENTRY]
    reconciles = [d for d in dispatches if d.command.kind is CommandKind.RECONCILE]
    if len(entries) != 1 or len(reconciles) != 1:
        return None
    entry, reconcile = entries[0], reconciles[0]
    if not entry.requires_lookup or entry.should_dispatch:
        return None
    if not (reconcile.requires_lookup or reconcile.should_dispatch):
        return None
    client_order_id = execution.client_order_id
    if not (
        execution.state is PaperExecutionState.SUBMISSION_UNCERTAIN
        and execution.broker_order_id is None
        and execution.filled_quantity == 0
        and client_order_id_for(entry.command.idempotency_key) == client_order_id
        and reconcile.command.lookup_client_order_id == client_order_id
        and reconcile.command.idempotency_key == f"reconcile:{client_order_id}"
        and reconcile.command.quantity == entry.command.quantity
        == execution.requested_quantity
    ):
        return None
    return reconcile


def _unsent_entry_abandon_reason(
    plan: PaperTradePlan, dispatch: JournaledDispatch, now: datetime,
    *, authority_killed: Callable[[], bool] | None = None,
) -> str | None:
    """PS-107: why a never-SENT entry reservation may no longer be dispatched."""
    if dispatch.command.kind is not CommandKind.SUBMIT_ENTRY or not dispatch.should_dispatch:
        return None
    if authority_killed is not None and authority_killed():
        # W-47 A4a: decided before the submission gate, like a stale reservation.
        return ENTRY_AUTHORITY_KILLED
    if now >= plan.expires_at:
        return "PLAN_EXPIRED"
    prepared_at = dispatch.prepared_at
    if prepared_at is not None and now - prepared_at > UNSENT_ENTRY_RESERVATION_MAX_AGE:
        return "UNSENT_RESERVATION_STALE"
    return None


def _recovery_submission_allowed(gates: PaperExecutionGates) -> bool:
    return all(
        (
            gates.provider_connectivity_enabled,
            gates.paper_order_submission_enabled,
            not gates.live_execution_enabled,
            not gates.kill_switch_engaged,
            gates.data_eligible,
            gates.event_eligible,
            gates.research_eligible,
            gates.cash_eligible,
            gates.exposure_eligible,
            gates.broker_policy_eligible,
            gates.reconciliation_clean,
        )
    )


def _recovery_risk_reduction_allowed(gates: PaperExecutionGates) -> bool:
    return (
        gates.provider_connectivity_enabled
        and gates.paper_order_submission_enabled
        and not gates.live_execution_enabled
    )


class PaperExecutionWorkflow:
    """Journal-first Paper execution with no hidden retry behavior."""

    def __init__(
        self,
        *,
        journal: PaperExecutionJournal,
        quote_source: ActivationQuoteSource,
        broker: PaperBroker,
        clock: Callable[[], datetime] | None = None,
        entry_fill_observation_reads: int = 0,
        entry_fill_observation_pause_seconds: float = ENTRY_FILL_OBSERVATION_PAUSE_SECONDS,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if (
            isinstance(entry_fill_observation_reads, bool)
            or not isinstance(entry_fill_observation_reads, int)
            or not 0 <= entry_fill_observation_reads <= 10
        ):
            raise ValueError("entry_fill_observation_reads must be an integer from 0 to 10.")
        if not 0 <= entry_fill_observation_pause_seconds <= 1:
            raise ValueError("entry_fill_observation_pause_seconds must be from 0 to 1.")
        self._journal = journal
        self._quote_source = quote_source
        self._broker = broker
        self._clock = clock or (lambda: datetime.now(UTC))
        self._entry_fill_observation_reads = entry_fill_observation_reads
        self._entry_fill_observation_pause_seconds = entry_fill_observation_pause_seconds
        self._sleep = sleep or time.sleep
        self._protection_codes: list[str] = []

    def activate(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        now: datetime,
        regular_session_open: bool,
        activation_observation: ActivationObservation | None = None,
        regular_session_close_at: datetime | None = None,
        context_observed_at: datetime | None = None,
        portfolio_entry_valid_until: datetime | None = None,
    ) -> PaperExecutionWorkflowResult:
        self._protection_codes = []
        observation = activation_observation
        eligibility = check_plan_eligibility(
            plan=plan,
            execution=execution,
            gates=gates,
            approval=approval,
            observation=activation_observation,
            now=now,
        )
        if eligibility.reasons == ("ACTIVATION_OBSERVATION_MISSING",):
            observation = activation_observation_from_alpaca(
                self._quote_source.activation_snapshot(plan.symbol),
                observed_at=now,
                regular_session_open=regular_session_open,
            )
            eligibility = check_plan_eligibility(
                plan=plan,
                execution=execution,
                gates=gates,
                approval=approval,
                observation=observation,
                now=now,
            )
        broker_calls = 0
        entry_submission_attempted = False
        if eligibility.outcome is EligibilityOutcome.ELIGIBLE:
            transition = request_submission(execution, plan, eligibility)
            execution = transition.execution
            command = transition.commands[0]
            prepared = self._journal.prepare_entry_submission(
                plan=plan,
                execution=execution,
                command=command,
                prepared_at=now,
            )
            if prepared.command != command:
                transition = quarantine_execution(execution, "JOURNALED_COMMAND_MISMATCH")
                execution = transition.execution
                self._journal.journal_transition(
                    plan=plan,
                    transition=transition,
                    broker_order=None,
                    recorded_at=now,
                )
            elif prepared.should_dispatch:
                (execution, broker_calls, entry_submission_attempted,
                 eligibility) = self._dispatch_entry(
                    plan=plan,
                    execution=execution,
                    prepared=prepared, now=context_observed_at or now,
                    gates=gates, approval=approval,
                    observation=observation, regular_session_close_at=regular_session_close_at,
                    portfolio_entry_valid_until=portfolio_entry_valid_until,
                    regular_session_open=regular_session_open,
                )
            elif prepared.requires_lookup:
                execution, broker_calls = self._lookup_entry_after_sent(
                    plan, execution, prepared, now
                )
        return self._result(
            plan,
            execution,
            eligibility,
            now,
            broker_calls,
            entry_submission_attempted=entry_submission_attempted,
        )

    def reconcile(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        now: datetime,
    ) -> PaperExecutionWorkflowResult:
        self._protection_codes = []
        eligibility = check_plan_eligibility(
            plan=plan,
            execution=execution,
            gates=gates,
            approval=approval,
            observation=None,
            now=now,
        )
        if not gates.provider_connectivity_enabled or not execution.submission_requested:
            return self._result(plan, execution, eligibility, now, 0)
        try:
            if execution.broker_order_id is None:
                order = self._broker.get_order_by_client_order_id(execution.client_order_id)
            else:
                order = self._broker.get_order(execution.broker_order_id)
        except AlpacaPaperError:
            return self._result(plan, execution, eligibility, now, 1)
        broker_calls = 1
        transition = self._transition_for_order(plan, execution, order, now)
        execution = transition.execution
        dispatches = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        if gates.paper_order_submission_enabled:
            execution, followup_calls = self._dispatch_followups(
                plan=plan,
                execution=execution,
                dispatches=dispatches,
                now=now,
            )
            broker_calls += followup_calls
        if (
            execution.state is PaperExecutionState.QUARANTINED
            and execution.filled_quantity > execution.protected_quantity
        ):
            if _recovery_risk_reduction_allowed(gates):
                execution, recovery_calls = self._recover_quarantined_protection(
                    plan, execution, now
                )
                broker_calls += recovery_calls
            else:
                self._protection_codes.append("PS101_PROTECTION_RECOVERY_GATED")
        return self._result(plan, execution, eligibility, now, broker_calls)

    def recover_entry_dispatches(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatches: tuple[JournaledDispatch, ...],
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        now: datetime,
        regular_session_open: bool = False,
        regular_session_close_at: datetime | None = None,
        context_observed_at: datetime | None = None,
        portfolio_entry_valid_until: datetime | None = None,
    ) -> PaperExecutionWorkflowResult:
        """Resume durable entry-lifecycle work without replaying sent mutations."""
        self._protection_codes = []
        eligibility = check_plan_eligibility(
            plan=plan,
            execution=execution,
            gates=gates,
            approval=approval,
            observation=None,
            now=now,
        )
        if not dispatches:
            return self._result(plan, execution, eligibility, now, 0)
        dispatch_ids = {dispatch.dispatch_id for dispatch in dispatches}
        idempotency_keys = {
            dispatch.command.idempotency_key for dispatch in dispatches
        }
        entry_dispatches = tuple(
            dispatch
            for dispatch in dispatches
            if dispatch.command.kind is CommandKind.SUBMIT_ENTRY
        )
        protection_quantity = sum(
            dispatch.command.quantity
            for dispatch in dispatches
            if dispatch.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP
        )
        lookup_pair_reconcile = (
            _entry_lookup_reconcile_pair(execution, dispatches)
            if entry_dispatches
            else None
        )
        if (
            len(dispatch_ids) != len(dispatches)
            or len(idempotency_keys) != len(dispatches)
            or any(
                not _entry_recovery_dispatch_matches(plan, execution, dispatch)
                for dispatch in dispatches
            )
            or (
                entry_dispatches
                and len(dispatches) != 1
                and lookup_pair_reconcile is None
            )
            or protection_quantity
            > execution.filled_quantity - execution.protected_quantity
        ):
            transition = quarantine_execution(execution, "ENTRY_RECOVERY_DISPATCH_INVALID")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return self._result(plan, transition.execution, eligibility, now, 0)
        if not gates.provider_connectivity_enabled:
            return self._result(plan, execution, eligibility, now, 0)

        entry_submission_attempted = False
        if lookup_pair_reconcile is not None:
            # W-47 B1: one read-only lookup through the RECONCILE; the entry is
            # never resubmitted. LOOKUP_ACKNOWLEDGED resolves its UNKNOWN attempt.
            execution, broker_calls = self._dispatch_uncertain_lookup(
                plan, execution, lookup_pair_reconcile, now
            )
        elif entry_dispatches:
            dispatch = entry_dispatches[0]
            if dispatch.requires_lookup:
                execution, broker_calls = self._lookup_entry_after_sent(
                    plan, execution, dispatch, now
                )
            elif dispatch.should_dispatch and (
                abandon_reason := _unsent_entry_abandon_reason(
                    plan, dispatch, self._clock(),
                    authority_killed=self._journal.entry_authority_killed,
                )
            ) is not None:
                # PS-107: decided before the submission gate, so an unavailable
                # recovery context cannot keep a stale reservation pending, and a
                # stale reservation is never submitted late.
                execution, broker_calls, _ = self._abandon_unsent_entry(
                    plan, execution, dispatch, abandon_reason,
                )
            elif dispatch.should_dispatch and _recovery_submission_allowed(gates):
                snapshot = self._quote_source.activation_snapshot(plan.symbol)
                received_at = self._clock()
                observation = activation_observation_from_alpaca(
                    snapshot, observed_at=received_at, regular_session_open=regular_session_open,
                )
                (
                    execution,
                    broker_calls,
                    entry_submission_attempted,
                    eligibility,
                ) = self._dispatch_entry(
                    plan=plan,
                    execution=execution,
                    prepared=dispatch, now=context_observed_at or now,
                    gates=gates, approval=approval,
                    observation=observation, regular_session_close_at=regular_session_close_at,
                    portfolio_entry_valid_until=portfolio_entry_valid_until,
                    regular_session_open=regular_session_open,
                )
            else:
                broker_calls = 0
        else:
            executable = tuple(
                dispatch
                for dispatch in dispatches
                if dispatch.requires_lookup
                or dispatch.command.kind is CommandKind.RECONCILE
                or _recovery_risk_reduction_allowed(gates)
            )
            execution, broker_calls = self._dispatch_followups(
                plan=plan,
                execution=execution,
                dispatches=executable,
                now=now,
            )
        return self._result(
            plan,
            execution,
            eligibility,
            now,
            broker_calls,
            entry_submission_attempted=entry_submission_attempted,
        )

    def _transition_for_order(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        order: AlpacaPaperOrder,
        now: datetime,
    ) -> Transition:
        try:
            observation = broker_observation_from_alpaca(order, observed_at=now)
        except BrokerOrderMappingError:
            return quarantine_execution(execution, "BROKER_ORDER_MAPPING_FAILED")
        return apply_broker_observation(execution, plan, observation)

    def _dispatch_entry(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        prepared: JournaledDispatch,
        now: datetime,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        observation: ActivationObservation | None,
        regular_session_close_at: datetime | None,
        portfolio_entry_valid_until: datetime | None = None,
        regular_session_open: bool = False,
    ) -> tuple[PaperExecution, int, bool, EligibilityReview]:
        context_at = now
        dispatch_at = self._clock()
        eligibility = self._unsent_entry_review(
            plan, gates, approval, observation, now, dispatch_at, regular_session_close_at,
            portfolio_entry_valid_until,
        )
        if (
            eligibility.outcome is EligibilityOutcome.WAIT
            and eligibility.reasons == ("STALE_OR_FUTURE_OBSERVATION",)
        ):
            # PS-107: the claim-time quote aged past five seconds during the
            # journal writes. Read one fresh snapshot and recheck everything,
            # still bounded by the original dispatch context age.
            snapshot = self._quote_source.activation_snapshot(plan.symbol)
            dispatch_at = self._clock()
            observation = activation_observation_from_alpaca(
                snapshot, observed_at=dispatch_at, regular_session_open=regular_session_open,
            )
            eligibility = self._unsent_entry_review(
                plan, gates, approval, observation, context_at, dispatch_at,
                regular_session_close_at, portfolio_entry_valid_until,
            )
            if eligibility.outcome not in {
                EligibilityOutcome.ELIGIBLE, EligibilityOutcome.CANCEL_PERMANENTLY,
            }:
                execution, calls, _ = self._abandon_unsent_entry(
                    plan, execution, prepared, "DISPATCH_OBSERVATION_STALE",
                )
                return execution, calls, False, eligibility
        if eligibility.outcome is not EligibilityOutcome.ELIGIBLE:
            calls = 0
            if eligibility.outcome is EligibilityOutcome.CANCEL_PERMANENTLY:
                execution, calls, abandoned = self._abandon_unsent_entry(
                    plan, execution, prepared, "DISPATCH_REVALIDATION_CANCELED",
                )
                if not abandoned and execution.state is PaperExecutionState.SUBMISSION_PENDING:
                    execution = self._quarantine_unsent_entry(plan, execution, dispatch_at)
            return execution, calls, False, eligibility
        now = dispatch_at
        command = prepared.command
        request = PaperOrderRequest(
            symbol=plan.symbol,
            quantity=command.quantity,
            side=PaperOrderSide.BUY,
            order_type=PaperOrderType.LIMIT,
            time_in_force=PaperTimeInForce.DAY,
            idempotency_key=command.idempotency_key,
            limit_price=command.maximum_limit_price,
        )
        if client_order_id_for(request.idempotency_key) != execution.client_order_id:
            transition = quarantine_execution(execution, "CLIENT_ORDER_ID_DERIVATION_MISMATCH")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 0, False, eligibility
        try:
            sent = self._journal.mark_dispatch_sent(
                dispatch_id=prepared.dispatch_id, sent_at=now
            )
        except EntryAuthorityKilledBeforeSent:
            # W-47 A4a: the kill committed first; this reservation never crosses
            # SENT. Verified PS-107 abandonment; a failed lookup leaves it pending
            # and the next attempt is refused again.
            execution, calls, _ = self._abandon_unsent_entry(
                plan, execution, prepared, ENTRY_AUTHORITY_KILLED,
            )
            return execution, calls, False, eligibility
        if not sent:
            recovered, calls = self._lookup_entry_after_sent(
                plan, execution, prepared, now
            )
            return recovered, calls, False, eligibility
        # The SENT transaction itself may have crossed a boundary. Once SENT
        # is durable we cannot retry a mutation; retain explicit quarantine.
        sent_at = self._clock()
        eligibility = self._unsent_entry_review(
            plan, gates, approval, observation, context_at, sent_at, regular_session_close_at,
            portfolio_entry_valid_until,
        )
        if eligibility.outcome is not EligibilityOutcome.ELIGIBLE:
            execution = self._quarantine_unsent_entry(plan, execution, sent_at)
            return execution, 0, False, eligibility
        now = sent_at
        try:
            order = self._broker.submit_order(request)
        except AlpacaPaperAmbiguousSubmission:
            self._journal.record_dispatch_outcome(
                dispatch_id=prepared.dispatch_id,
                outcome=DispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            transition = mark_submission_uncertain(execution)
            dispatches = self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            reconciled, calls = self._dispatch_followups(
                plan=plan,
                execution=transition.execution,
                dispatches=dispatches,
                now=now,
            )
            return reconciled, 1 + calls, True, eligibility
        except AlpacaPaperError as error:
            self._journal.record_dispatch_outcome(
                dispatch_id=prepared.dispatch_id,
                outcome=DispatchOutcome.REJECTED,
                broker_order=None,
                recorded_at=now,
                rejection=error.rejection_details(),
            )
            transition = mark_submission_rejected(execution)
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 1, True, eligibility

        self._journal.record_dispatch_outcome(
            dispatch_id=prepared.dispatch_id,
            outcome=DispatchOutcome.ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        transition = self._transition_for_order(plan, execution, order, now)
        dispatches = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        execution, calls = self._dispatch_followups(
            plan=plan,
            execution=transition.execution,
            dispatches=dispatches,
            now=now,
        )
        execution, observe_calls = self._observe_acknowledged_entry(plan, execution)
        return execution, 1 + calls + observe_calls, True, eligibility

    def _observe_acknowledged_entry(
        self, plan: PaperTradePlan, execution: PaperExecution,
    ) -> tuple[PaperExecution, int]:
        """PS-091: bounded same-cycle re-reads of a working, acknowledged entry.

        Each read is a GET by broker order ID, stamped with its own receive time
        (monotonic after the ACK). A changed order goes through the ordinary
        journal-first path: the observation and any ENSURE_PROTECTIVE_STOP or
        CANCEL_ENTRY_REMAINDER intent commit before the broker call, a partial
        fill is protected for the filled quantity and its remainder canceled,
        and an ambiguous stop is resolved by lookup. Reading stops at the first
        change, failed read or discrepancy; the next cycle reconciles the rest.
        """
        calls = 0
        for _ in range(self._entry_fill_observation_reads):
            if not (
                execution.state is PaperExecutionState.SUBMITTED
                and execution.broker_order_id is not None
                and execution.filled_quantity == 0
                and execution.protected_quantity == 0
                and not execution.cancel_requested
                and not execution.discrepancy_codes
            ):
                break
            self._sleep(self._entry_fill_observation_pause_seconds)
            try:
                order = self._broker.get_order(execution.broker_order_id)
            except AlpacaPaperError:
                return execution, calls + 1
            calls += 1
            observed_at = self._clock()
            transition = self._transition_for_order(plan, execution, order, observed_at)
            if (
                transition.execution == execution
                or (
                    transition.execution.state is PaperExecutionState.SUBMITTED
                    and transition.execution.filled_quantity == 0
                    and not transition.commands
                    and not transition.discrepancy_codes
                )
            ):
                # Still working and unfilled: nothing new to journal.
                continue
            dispatches = self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=order,
                recorded_at=observed_at,
            )
            execution, followup_calls = self._dispatch_followups(
                plan=plan,
                execution=transition.execution,
                dispatches=dispatches,
                now=observed_at,
            )
            calls += followup_calls
            break
        return execution, calls

    def _abandon_unsent_entry(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        reason: str,
    ) -> tuple[PaperExecution, int, bool]:
        """PS-107: retire a never-SENT entry reservation after a broker absence check.

        The client-order-id lookup runs first. A found order takes the ordinary
        lookup/ACK path (never abandoned); a failed lookup changes nothing. Only
        a definitive not-found reaches the journal, which abandons under the
        attempt lock and refuses if SENT (or any attempt event) exists.
        Returns (execution, broker calls, abandoned).
        """
        if reason not in UNSENT_ENTRY_ABANDON_REASONS:
            raise ValueError("Unsupported unsent entry abandonment reason.")
        try:
            order = self._broker.get_order_by_client_order_id(execution.client_order_id)
        except AlpacaPaperOrderNotFound:
            order = None
        except AlpacaPaperError:
            return execution, 1, False
        observed_at = self._clock()
        if order is not None:
            updated, calls = self._journal_entry_lookup_order(
                plan, execution, dispatch, order, observed_at
            )
            return updated, 1 + calls, False
        if not self._journal.abandon_unsent_entry_dispatch(
            plan=plan,
            execution=execution,
            dispatch_id=dispatch.dispatch_id,
            observed_at=observed_at,
            reason_code=reason,
        ):
            return execution, 1, False
        return mark_submission_rejected(execution).execution, 1, True

    def _quarantine_unsent_entry(
        self, plan: PaperTradePlan, execution: PaperExecution, now: datetime,
    ) -> PaperExecution:
        transition = quarantine_execution(execution, "ENTRY_DISPATCH_REVALIDATION_FAILED")
        self._journal.journal_transition(
            plan=plan, transition=transition, broker_order=None, recorded_at=now,
        )
        return transition.execution

    @staticmethod
    def _unsent_entry_review(
        plan: PaperTradePlan, gates: PaperExecutionGates, approval: ExecutionApproval,
        observation: ActivationObservation | None, cycle_at: datetime, now: datetime,
        close_at: datetime | None, portfolio_entry_valid_until: datetime | None = None,
    ) -> EligibilityReview:
        if portfolio_entry_valid_until is not None and (
            portfolio_entry_valid_until.tzinfo is None
            or portfolio_entry_valid_until.utcoffset() is None
            or not cycle_at <= now < portfolio_entry_valid_until
        ):
            return EligibilityReview(
                EligibilityOutcome.WAIT, ("PROTECTED_EXIT_DEGRADATION_EXPIRED",), (),
            )
        if not timedelta(0) <= now - cycle_at <= timedelta(seconds=60):
            return EligibilityReview(EligibilityOutcome.WAIT, ("DISPATCH_CONTEXT_STALE",), ())
        if observation is not None and close_at is not None:
            observation = replace(
                observation,
                regular_session_open=observation.regular_session_open and now < close_at,
            )
        # Inspect a pristine view only. The persisted submit-once identity and
        # durable attempt remain consumed, including on wait or quarantine.
        return check_plan_eligibility(
            plan=plan, execution=new_paper_execution(plan), gates=gates, approval=approval,
            observation=observation, now=now,
        )

    def _lookup_entry_after_sent(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """Resolve a durable SENT entry without ever replaying its POST."""
        try:
            order = self._broker.get_order_by_client_order_id(execution.client_order_id)
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            transition = mark_submission_uncertain(execution)
            followups = self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            updated, calls = self._dispatch_followups(
                plan=plan,
                execution=transition.execution,
                dispatches=followups,
                now=now,
            )
            return updated, 1 + calls
        updated, calls = self._journal_entry_lookup_order(plan, execution, dispatch, order, now)
        return updated, 1 + calls

    def _journal_entry_lookup_order(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        order: AlpacaPaperOrder,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """Journal a broker order found by client ID, then its follow-ups."""
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=DispatchOutcome.ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        transition = self._transition_for_order(plan, execution, order, now)
        followups = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        return self._dispatch_followups(
            plan=plan,
            execution=transition.execution,
            dispatches=followups,
            now=now,
        )

    def _dispatch_followups(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatches: tuple[JournaledDispatch, ...],
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """Dispatch journaled follow-ups; a new stop waits for a terminal entry.

        PS-101 (c): the remainder cancel goes first. A new protective SELL is
        never sent while the entry BUY can still fill (Alpaca rejects the
        opposite-side order as a potential wash trade): the entry is re-read,
        a bounded number of times, until the broker reports it terminal. If it
        is still working, the stop stays journaled and unsent for the next
        cycle. A SENT stop is only ever resolved by lookup.
        """
        calls = 0
        priority = {
            CommandKind.CANCEL_ENTRY_REMAINDER: 1,
            CommandKind.ENSURE_PROTECTIVE_STOP: 2,
            CommandKind.RECONCILE: 3,
            CommandKind.SUBMIT_ENTRY: 4,
        }

        def order(item: JournaledDispatch) -> int:
            # A SENT stop is resolved by a read-only lookup first; new mutations
            # follow: the remainder cancel, then any new stop.
            if item.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP and item.requires_lookup:
                return 0
            return priority[item.command.kind]

        queue = sorted(
            (
                item
                for item in dispatches
                if item.should_dispatch or item.requires_lookup
            ),
            key=order,
        )
        seen = {item.command.idempotency_key for item in queue}
        while queue:
            dispatch = queue.pop(0)
            command = dispatch.command
            if command.kind is CommandKind.CANCEL_ENTRY_REMAINDER:
                if dispatch.requires_lookup:
                    execution, cancel_calls = self._lookup_cancel_after_sent(
                        plan, execution, dispatch, now
                    )
                else:
                    execution, cancel_calls = self._dispatch_cancel(
                        plan, execution, dispatch, now
                    )
                calls += cancel_calls
            elif command.kind is CommandKind.ENSURE_PROTECTIVE_STOP:
                if dispatch.requires_lookup:
                    execution, protection_calls = self._lookup_protection_after_sent(
                        plan, execution, dispatch, now
                    )
                    calls += protection_calls
                    continue
                execution, terminal, read_calls, observed = self._await_terminal_entry(
                    plan, execution
                )
                calls += read_calls
                fresh = [
                    item
                    for item in observed
                    if (item.should_dispatch or item.requires_lookup)
                    and item.command.idempotency_key not in seen
                ]
                seen.update(item.command.idempotency_key for item in fresh)
                queue = sorted((*queue, *fresh), key=order)
                if not terminal:
                    self._protection_codes.append("PROTECTION_DEFERRED_ENTRY_NOT_TERMINAL")
                    continue
                if execution.state is PaperExecutionState.QUARANTINED:
                    execution, protection_calls = self._guarded_quarantine_protection(
                        plan, execution, dispatch, now
                    )
                else:
                    execution, protection_calls = self._dispatch_protection(
                        plan, execution, dispatch, now
                    )
                calls += protection_calls
            elif command.kind is CommandKind.RECONCILE:
                execution, lookup_calls = self._dispatch_uncertain_lookup(
                    plan, execution, dispatch, now
                )
                calls += lookup_calls
        return execution, calls

    def _await_terminal_entry(
        self, plan: PaperTradePlan, execution: PaperExecution,
    ) -> tuple[PaperExecution, bool, int, tuple[JournaledDispatch, ...]]:
        """Read the entry until the broker can no longer fill it (bounded).

        Each changed read goes through the ordinary journal-first transition;
        its follow-ups (e.g. a stop for a late fill) are returned to the caller.
        """
        if broker_status_is_terminal(execution.last_broker_status):
            return execution, True, 0, ()
        if execution.broker_order_id is None:
            return execution, False, 0, ()
        calls = 0
        followups: list[JournaledDispatch] = []
        for index in range(max(1, self._entry_fill_observation_reads)):
            if index:
                self._sleep(self._entry_fill_observation_pause_seconds)
            try:
                order = self._broker.get_order(execution.broker_order_id)
            except AlpacaPaperError:
                return execution, False, calls + 1, tuple(followups)
            calls += 1
            observed_at = self._clock()
            transition = self._transition_for_order(plan, execution, order, observed_at)
            if (
                transition.execution != execution
                or transition.commands
                or transition.discrepancy_codes
            ):
                followups.extend(
                    self._journal.journal_transition(
                        plan=plan,
                        transition=transition,
                        broker_order=order,
                        recorded_at=observed_at,
                    )
                )
                execution = transition.execution
            if broker_status_is_terminal(execution.last_broker_status):
                return execution, True, calls, tuple(followups)
            if transition.discrepancy_codes:
                break
        return execution, False, calls, tuple(followups)

    def _recover_quarantined_protection(
        self, plan: PaperTradePlan, execution: PaperExecution, now: datetime,
    ) -> tuple[PaperExecution, int]:
        """PS-101 (b): one bounded recovery stop for a quarantined, terminal entry.

        Preconditions, all fail-closed: the entry is QUARANTINED only for a
        protection-related reason, its order is terminal at the broker, and the
        journal shows filled > protected. The broker is then read (positions and
        open orders for the symbol): there must be no open BUY, no unknown or
        external open SELL, and a long position equal to the entry fill; live
        system stops at the plan's initial stop count as coverage. Only the
        uncovered quantity is protected, at the plan's initial stop, GTC,
        journaled before the POST under a new deterministic key, resolved by
        lookup if ambiguous, and at most MAX_PROTECTION_RECOVERY_ATTEMPTS times
        per episode. The entry stays QUARANTINED; a confirmed stop raises its
        protected quantity so exit supervision can adopt the position.
        """
        codes = _local_recovery_codes(execution)
        if codes:
            return self._recovery_blocked(plan, execution, codes, now), 0
        broker_codes, uncovered, calls = self._protection_broker_codes(plan, execution)
        if broker_codes:
            return self._recovery_blocked(plan, execution, broker_codes, now), calls
        assert uncovered is not None
        if uncovered > execution.filled_quantity - execution.protected_quantity:
            return self._recovery_blocked(
                plan, execution, ("PS101_LIVE_COVERAGE_BELOW_JOURNAL",), now,
            ), calls
        dispatch = self._journal.prepare_protection_recovery(
            plan=plan, execution=execution, quantity=uncovered, prepared_at=now,
        )
        if dispatch is None:
            return self._recovery_blocked(
                plan, execution, ("PS101_RECOVERY_ATTEMPTS_EXHAUSTED",), now,
            ), calls
        if dispatch.requires_lookup:
            recovered, lookup_calls = self._lookup_protection_after_sent(
                plan, execution, dispatch, now
            )
            calls += lookup_calls
        elif not _recovery_command_matches(plan, execution, dispatch.command, uncovered):
            return self._recovery_blocked(
                plan, execution, ("PS101_PENDING_RECOVERY_COMMAND_MISMATCH",), now,
            ), calls
        else:
            recovered, submit_calls = self._dispatch_protection(
                plan, execution, dispatch, now
            )
            calls += submit_calls
        if recovered.protected_quantity > execution.protected_quantity:
            self._protection_codes.append("PS101_RECOVERY_STOP_CONFIRMED")
        else:
            self._protection_codes.append("PS101_RECOVERY_STOP_NOT_CONFIRMED")
        return recovered, calls

    def _guarded_quarantine_protection(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """An unsent stop of a quarantined entry passes the PS-101 broker checks."""
        broker_codes, uncovered, calls = self._protection_broker_codes(plan, execution)
        if broker_codes or uncovered is None or dispatch.command.quantity > uncovered:
            codes = broker_codes or ("PS101_PENDING_RECOVERY_COMMAND_MISMATCH",)
            return self._recovery_blocked(plan, execution, codes, now), calls
        execution, submit_calls = self._dispatch_protection(plan, execution, dispatch, now)
        return execution, calls + submit_calls

    def _recovery_blocked(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        codes: tuple[str, ...],
        now: datetime,
    ) -> PaperExecution:
        self._protection_codes.extend(codes)
        self._journal.record_protection_recovery_blocked(
            plan=plan, execution=execution, codes=codes, recorded_at=now,
        )
        return execution

    def _protection_broker_codes(
        self, plan: PaperTradePlan, execution: PaperExecution,
    ) -> tuple[tuple[str, ...], int | None, int]:
        """Read-only broker truth for the symbol: (blocking codes, uncovered, calls)."""
        try:
            positions = self._broker.list_positions()
            open_orders = self._broker.list_orders(
                status="open", limit=_OPEN_ORDER_READ_LIMIT, symbols=(plan.symbol,),
            )
        except (AlpacaPaperError, ValueError):
            return ("PS101_BROKER_READ_FAILED",), None, 2
        codes: list[str] = []
        if len(open_orders) >= _OPEN_ORDER_READ_LIMIT:
            codes.append("PS101_OPEN_ORDERS_INCOMPLETE")
        quantity = _long_position_quantity(positions, plan.symbol)
        if quantity is None:
            codes.append("PS101_BROKER_POSITION_INVALID")
        elif quantity == 0:
            codes.append("PS101_NO_BROKER_POSITION")
        elif quantity != execution.filled_quantity:
            codes.append("PS101_POSITION_FILL_MISMATCH")
        system_stop_ids = _system_stop_client_order_ids(plan, execution)
        covered = 0
        for order in open_orders:
            if order.symbol != plan.symbol:
                codes.append("PS101_OPEN_ORDER_SYMBOL_MISMATCH")
            elif order.side is PaperOrderSide.BUY:
                codes.append("PS101_OPEN_BUY_PRESENT")
            elif (
                order.client_order_id in system_stop_ids
                and order.order_type == PaperOrderType.STOP.value
                and order.time_in_force == PaperTimeInForce.GTC.value
                and order.stop_price == plan.initial_stop
                and order.quantity == order.quantity.to_integral_value()
                and order.filled_quantity == order.filled_quantity.to_integral_value()
            ):
                covered += int(order.quantity - order.filled_quantity)
            else:
                codes.append("PS101_UNKNOWN_OPEN_SELL_PRESENT")
        uncovered = None if quantity is None else quantity - covered
        if not codes and uncovered is not None and uncovered <= 0:
            codes.append("PS101_SYSTEM_PROTECTION_ALREADY_LIVE")
        return tuple(dict.fromkeys(codes)), uncovered, 2

    def _dispatch_cancel(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        broker_order_id = dispatch.command.broker_order_id
        if broker_order_id is None:
            transition = quarantine_execution(execution, "CANCEL_COMMAND_MISSING_BROKER_ORDER_ID")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 0
        if not self._journal.mark_dispatch_sent(
            dispatch_id=dispatch.dispatch_id, sent_at=now
        ):
            return self._lookup_cancel_after_sent(plan, execution, dispatch, now)
        try:
            self._broker.cancel_order(broker_order_id)
        except AlpacaPaperError:
            outcome = DispatchOutcome.UNKNOWN
        else:
            outcome = DispatchOutcome.CANCEL_REQUESTED
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=outcome,
            broker_order=None,
            recorded_at=now,
        )
        return execution, 1

    def _lookup_cancel_after_sent(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """Resolve a durable SENT cancel by reading; never replay its DELETE."""
        broker_order_id = dispatch.command.broker_order_id
        if broker_order_id is None:
            transition = quarantine_execution(
                execution, "CANCEL_COMMAND_MISSING_BROKER_ORDER_ID"
            )
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 0
        try:
            order = self._broker.get_order(broker_order_id)
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            return execution, 1

        transition = self._transition_for_order(plan, execution, order, now)
        status_class = classify_order_status(order.status)
        resolved = status_class in {
            AlpacaOrderStatusClass.CANCEL_PENDING,
            AlpacaOrderStatusClass.FILLED,
            AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        }
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=(
                DispatchOutcome.CANCEL_REQUESTED
                if resolved
                else DispatchOutcome.UNKNOWN
            ),
            broker_order=None,
            recorded_at=now,
        )
        followups = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        unrelated_followups = tuple(
            item
            for item in followups
            if item.command.idempotency_key != dispatch.command.idempotency_key
        )
        updated, calls = self._dispatch_followups(
            plan=plan,
            execution=transition.execution,
            dispatches=unrelated_followups,
            now=now,
        )
        return updated, 1 + calls

    def _dispatch_uncertain_lookup(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        client_order_id = dispatch.command.lookup_client_order_id
        if client_order_id != execution.client_order_id:
            transition = quarantine_execution(execution, "LOOKUP_CLIENT_ORDER_ID_MISMATCH")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 0
        try:
            order = self._broker.get_order_by_client_order_id(client_order_id)
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return execution, 1
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=DispatchOutcome.LOOKUP_ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        transition = self._transition_for_order(plan, execution, order, now)
        followups = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        updated, calls = self._dispatch_followups(
            plan=plan,
            execution=transition.execution,
            dispatches=followups,
            now=now,
        )
        return updated, 1 + calls

    def _dispatch_protection(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        command = dispatch.command
        request = PaperOrderRequest(
            symbol=plan.symbol,
            quantity=command.quantity,
            side=PaperOrderSide.SELL,
            order_type=PaperOrderType.STOP,
            time_in_force=PaperTimeInForce.GTC,
            idempotency_key=command.idempotency_key,
            stop_price=command.protective_stop_price,
        )
        if not self._journal.mark_dispatch_sent(
            dispatch_id=dispatch.dispatch_id, sent_at=now
        ):
            return self._lookup_protection_after_sent(plan, execution, dispatch, now)
        try:
            order = self._broker.submit_order(request)
        except AlpacaPaperAmbiguousSubmission:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            calls = 1
            try:
                order = self._broker.get_order_by_client_order_id(
                    client_order_id_for(command.idempotency_key)
                )
            except AlpacaPaperError:
                transition = quarantine_execution(execution, "PROTECTIVE_SUBMISSION_UNRESOLVED")
                self._journal.journal_transition(
                    plan=plan,
                    transition=transition,
                    broker_order=None,
                    recorded_at=now,
                )
                return transition.execution, calls + 1
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.LOOKUP_ACKNOWLEDGED,
                broker_order=order,
                recorded_at=now,
            )
            calls += 1
        except AlpacaPaperError as error:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.REJECTED,
                broker_order=None,
                recorded_at=now,
                rejection=error.rejection_details(),
            )
            transition = quarantine_execution(execution, "PROTECTIVE_SUBMISSION_REJECTED")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 1
        else:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.ACKNOWLEDGED,
                broker_order=order,
                recorded_at=now,
            )
            calls = 1

        if not _protection_matches(order, plan, command):
            transition = quarantine_execution(execution, "PROTECTIVE_ORDER_MISMATCH")
        else:
            transition = confirm_protection(
                execution,
                protected_quantity=execution.protected_quantity + command.quantity,
            )
        self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        return transition.execution, calls

    def _lookup_protection_after_sent(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        dispatch: JournaledDispatch,
        now: datetime,
    ) -> tuple[PaperExecution, int]:
        """Resolve a durable SENT protective order without replaying its POST."""
        command = dispatch.command
        try:
            order = self._broker.get_order_by_client_order_id(
                client_order_id_for(command.idempotency_key)
            )
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=DispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            transition = quarantine_execution(execution, "PROTECTIVE_SUBMISSION_UNRESOLVED")
            self._journal.journal_transition(
                plan=plan,
                transition=transition,
                broker_order=None,
                recorded_at=now,
            )
            return transition.execution, 1
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=DispatchOutcome.ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        if not _protection_matches(order, plan, command):
            transition = quarantine_execution(execution, "PROTECTIVE_ORDER_MISMATCH")
        else:
            transition = confirm_protection(
                execution,
                protected_quantity=execution.protected_quantity + command.quantity,
            )
        self._journal.journal_transition(
            plan=plan,
            transition=transition,
            broker_order=order,
            recorded_at=now,
        )
        return transition.execution, 1

    def _result(
        self,
        plan: PaperTradePlan,
        execution: PaperExecution,
        eligibility: EligibilityReview,
        now: datetime,
        broker_calls: int,
        *,
        entry_submission_attempted: bool = False,
    ) -> PaperExecutionWorkflowResult:
        reconciliation = self._journal.reconciliation_report(plan=plan, execution=execution)
        review = build_review_report(execution, eligibility, reconciliation)
        self._journal.record_review(report=review, recorded_at=now)
        return PaperExecutionWorkflowResult(
            execution=execution,
            eligibility=eligibility,
            reconciliation=reconciliation,
            review=review,
            broker_calls=broker_calls,
            entry_submission_attempted=entry_submission_attempted,
            protection_recovery_codes=tuple(dict.fromkeys(self._protection_codes)),
        )


def _protection_matches(
    order: AlpacaPaperOrder,
    plan: PaperTradePlan,
    command: ExecutionCommand,
) -> bool:
    return (
        order.client_order_id == client_order_id_for(command.idempotency_key)
        and order.symbol == plan.symbol
        and order.side is PaperOrderSide.SELL
        and order.order_type == PaperOrderType.STOP.value
        and order.time_in_force == PaperTimeInForce.GTC.value
        and order.quantity == Decimal(command.quantity)
        and order.stop_price == plan.initial_stop
    )


def _local_recovery_codes(execution: PaperExecution) -> tuple[str, ...]:
    codes: list[str] = []
    if execution.state is not PaperExecutionState.QUARANTINED:
        codes.append("PS101_ENTRY_NOT_QUARANTINED")
    if execution.broker_order_id is None or not execution.submission_requested:
        codes.append("PS101_ENTRY_ORDER_UNBOUND")
    if not broker_status_is_terminal(execution.last_broker_status):
        codes.append("PS101_ENTRY_ORDER_NOT_TERMINAL")
    if not set(execution.discrepancy_codes) <= PROTECTION_RECOVERABLE_QUARANTINE_CODES:
        codes.append("PS101_QUARANTINE_REASON_NOT_RECOVERABLE")
    if execution.filled_quantity <= execution.protected_quantity:
        codes.append("PS101_NOTHING_UNPROTECTED")
    return tuple(codes)


def _long_position_quantity(
    positions: tuple[AlpacaPaperPosition, ...], symbol: str,
) -> int | None:
    rows = [position for position in positions if position.symbol == symbol]
    if not rows:
        return 0
    if len(rows) > 1:
        return None
    position = rows[0]
    quantity = position.quantity
    if (
        position.side is not AlpacaPositionSide.LONG
        or not quantity.is_finite()
        or quantity != quantity.to_integral_value()
        or quantity <= 0
    ):
        return None
    return int(quantity)


def _system_stop_client_order_ids(
    plan: PaperTradePlan, execution: PaperExecution,
) -> frozenset[str]:
    """Client IDs of every entry-owned initial stop this plan can have sent."""
    entry_id = execution.client_order_id
    identities = {
        client_order_id_for(f"protect:{entry_id}:{filled}")
        for filled in range(1, plan.quantity + 1)
    }
    identities.update(
        client_order_id_for(protection_recovery_idempotency_key(entry_id, filled, attempt))
        for filled in range(1, plan.quantity + 1)
        for attempt in range(1, MAX_PROTECTION_RECOVERY_ATTEMPTS + 1)
    )
    return frozenset(identities)


def _recovery_command_matches(
    plan: PaperTradePlan,
    execution: PaperExecution,
    command: ExecutionCommand,
    uncovered: int,
) -> bool:
    return bool(
        command.kind is CommandKind.ENSURE_PROTECTIVE_STOP
        and command.idempotency_key.startswith(f"protect:{execution.client_order_id}:")
        and command.quantity == uncovered
        and command.broker_order_id == execution.broker_order_id
        and command.order_type == "STOP_MARKET"
        and command.time_in_force == "GTC"
        and command.order_class is None
        and command.maximum_limit_price is None
        and command.protective_stop_price == plan.initial_stop
        and command.lookup_client_order_id is None
    )


# PS-102: at most this many legacy refused stops are looked up per cycle (one
# read-only GET by client order ID each).
REJECTED_PROTECTIVE_STOP_LOOKUP_LIMIT = 5


class RejectedProtectiveStopResolver:
    """PS-102: close a refused entry-side stop only on a broker absence proof.

    Each candidate gets one read-only ``GET /v2/orders:by_client_order_id``.
    Only a definitive HTTP 404 (``AlpacaPaperOrderNotFound``) lets the journal
    append the terminal ``REJECTED`` fact (with the lookup). A found order, a
    mismatched answer or any other error leaves the row as it is and records
    an idempotent audit fact; it never sends, cancels or replaces anything.
    """

    def __init__(
        self,
        *,
        journal: RejectedProtectiveStopJournal,
        broker: ClientOrderLookupBroker,
        clock: Callable[[], datetime] | None = None,
        limit: int = REJECTED_PROTECTIVE_STOP_LOOKUP_LIMIT,
    ) -> None:
        if not 1 <= limit <= 50:
            raise ValueError("Rejected-stop lookup limit must be between 1 and 50.")
        self._journal = journal
        self._broker = broker
        self._clock = clock or (lambda: datetime.now(UTC))
        self._limit = limit

    def resolve_rejected_protective_stops(
        self, *, now: datetime
    ) -> RejectedProtectiveStopResolution:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware.")
        candidates = self._journal.list_unresolved_rejected_protective_stops(limit=self._limit)
        calls = 0
        resolved: list[str] = []
        unresolved: list[str] = []
        for stop in candidates:
            calls += 1
            try:
                order = self._broker.get_order_by_client_order_id(stop.client_order_id)
            except AlpacaPaperOrderNotFound:
                if self._journal.resolve_rejected_protective_stop(
                    stop=stop, looked_up_at=self._clock(), recorded_at=now,
                ):
                    resolved.append(stop.order_intent_id)
                else:
                    unresolved.append(stop.order_intent_id)
                continue
            except AlpacaPaperError:
                outcome = RejectedProtectiveStopOutcome.LOOKUP_UNRESOLVED
            else:
                # The broker holds an order under this client ID (or answered
                # for another one): never close the intent on that evidence.
                outcome = (
                    RejectedProtectiveStopOutcome.ORDER_FOUND
                    if order.client_order_id == stop.client_order_id
                    else RejectedProtectiveStopOutcome.LOOKUP_UNRESOLVED
                )
            self._journal.record_rejected_protective_stop_unresolved(
                stop=stop, outcome=outcome, recorded_at=now,
            )
            unresolved.append(stop.order_intent_id)
        return RejectedProtectiveStopResolution(
            broker_calls=calls, resolved=tuple(resolved), left_unresolved=tuple(unresolved),
        )
