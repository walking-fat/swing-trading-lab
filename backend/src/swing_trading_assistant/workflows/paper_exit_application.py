"""Journal-first application of pure Champion V1 Paper exit commands.

The workflow accepts only complete, current broker facts. It persists every
derived broker action before crossing a durable SENT boundary and has no blind
mutation retry path. Protective capacity is released and confirmed before any
replacement protection or regular-session market sell is submitted.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Protocol, runtime_checkable
from uuid import UUID

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperError,
    AlpacaPaperFill,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import (
    MAX_REFUSED_STOP_REPLACES,
    PriorProtection,
    initial_protection_recovery_transition,
    refused_replace_key_suffix,
    refused_replaces_counted,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY

_BROKER_FACT_MAX_AGE = timedelta(seconds=5)
# After a protective stop's cancel is confirmed, the replacement leg needs one
# more complete broker read. A read right after the cancel can be transiently
# unusable; re-read (read-only, no order call repeated) a few times in the same
# cycle instead of leaving the position without a broker stop until next cycle.
_POST_CANCEL_REFRESH_ATTEMPTS = 4
_POST_CANCEL_REFRESH_PAUSE_SECONDS = 0.5


# A discrepancy that could not be journaled as a quarantine this cycle.
EXIT_DISCREPANCY_NOT_RECORDED = "EXIT_DISCREPANCY_NOT_RECORDED"
# Its durable audit row could not be written either; the cycle stays blocked.
EXIT_DISCREPANCY_AUDIT_FAILED = "EXIT_DISCREPANCY_AUDIT_FAILED"
# PS-088: a refused runner-stop replace is retried on a later cycle, bounded.
EXIT_REPLACE_RETRY_WAITING = "EXIT_REPLACE_RETRY_WAITING_FOR_NEW_STOP"
EXIT_REPLACE_FALLBACK = "EXIT_REPLACE_FALLBACK_CANCEL_THEN_SUBMIT"
# W-04: a trailing-dead-money-v2 raise never falls back to cancel-then-submit.
EXIT_V2_RAISE_REPLACE_UNAVAILABLE = "EXIT_V2_RAISE_REPLACE_UNAVAILABLE_PRIOR_STOP_KEPT"
EXIT_V2_REPLACE_REFUSALS_EXHAUSTED = "EXIT_V2_REPLACE_REFUSALS_EXHAUSTED_PRIOR_STOP_KEPT"
# PS-104: a working full-exit sell inside its window covers the position.
EXIT_IN_PROGRESS = "EXIT_IN_PROGRESS"
# PS-104: the full-exit sell ended with shares left; the last stop was restored.
FULL_EXIT_TERMINAL_PROTECTION_RESTORED = "FULL_EXIT_TERMINAL_PROTECTION_RESTORED"
# PS-104: ... and it could not be restored (journal chain unusable): fail closed.
FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE = "FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE"
# W-42 / PS-108: a closed-session cycle restored the released stop (journal-first,
# once per original sell command) for the shares an ended exit sell left uncovered.
CLOSED_SESSION_PROTECTION_RESTORED = "CLOSED_SESSION_PROTECTION_RESTORED"
# PS-108: a closed snapshot may carry exactly one sendable command kind. Any
# other command or broker action derived from closed facts is refused.
EXIT_CLOSED_SESSION_ACTION_REFUSED = "EXIT_CLOSED_SESSION_ACTION_REFUSED"
_FULL_EXIT_KINDS = frozenset(
    {
        PaperExitCommandKind.TIME_EXIT,
        PaperExitCommandKind.EVENT_EXIT,
        PaperExitCommandKind.EMERGENCY_EXIT,
    }
)


def refused_replace_code(count: int) -> str:
    """Names the bound: EXIT_REPLACE_REFUSED_<n>_OF_<max>."""
    return f"EXIT_REPLACE_REFUSED_{count}_OF_{MAX_REFUSED_STOP_REPLACES}"


class ExitApplicationStatus(StrEnum):
    APPLIED = "APPLIED"
    BLOCKED = "BLOCKED"
    QUARANTINED = "QUARANTINED"


class ExitBrokerActionKind(StrEnum):
    CANCEL_ORDER = "CANCEL_ORDER"
    SUBMIT_MARKET_SELL = "SUBMIT_MARKET_SELL"
    SUBMIT_STOP_SELL = "SUBMIT_STOP_SELL"
    # One atomic broker replace (PATCH) of a working protective stop: the old
    # order (cancel_identity) becomes `replaced`, the new order carries the
    # request's deterministic client ID. No gap, never two live sell stops.
    REPLACE_STOP_SELL = "REPLACE_STOP_SELL"


class ExitDispatchOutcome(StrEnum):
    ACKNOWLEDGED = "ACKNOWLEDGED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    LOOKUP_ACKNOWLEDGED = "LOOKUP_ACKNOWLEDGED"
    LOOKUP_CONFIRMED_ABSENT = "LOOKUP_CONFIRMED_ABSENT"
    LOOKUP_CONFIRMED_REJECTED = "LOOKUP_CONFIRMED_REJECTED"
    LOOKUP_TERMINAL_PARTIAL = "LOOKUP_TERMINAL_PARTIAL"
    LOOKUP_UNRESOLVED = "LOOKUP_UNRESOLVED"
    # A replace was confirmed not applied (no replacement order working) and
    # the prior stop was read back; the prior protection stays as it is.
    REPLACE_NOT_APPLIED = "REPLACE_NOT_APPLIED"


@dataclass(frozen=True, slots=True)
class PaperExitApplicationGates:
    provider_connectivity_enabled: bool = False
    paper_order_submission_enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.provider_connectivity_enabled, bool) or not isinstance(
            self.paper_order_submission_enabled, bool
        ):
            raise ValueError("Paper exit application gates must be boolean.")

    @property
    def open(self) -> bool:
        return self.provider_connectivity_enabled and self.paper_order_submission_enabled


@dataclass(frozen=True, slots=True)
class ExitOrderIdentity:
    broker_order_id: str
    client_order_id: str
    symbol: str
    quantity: int
    filled_quantity: int
    side: PaperOrderSide
    order_type: str
    time_in_force: str
    stop_price: Decimal | None


@dataclass(frozen=True, slots=True)
class ExitBrokerAction:
    action_id: str
    kind: ExitBrokerActionKind
    command_id: str
    cancel_identity: ExitOrderIdentity | None = None
    request: PaperOrderRequest | None = None

    def __post_init__(self) -> None:
        if self.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
            if self.cancel_identity is None or self.request is None:
                raise ValueError("Replace actions require the replaced order and a request.")
            return
        is_cancel = self.kind is ExitBrokerActionKind.CANCEL_ORDER
        if is_cancel != (self.cancel_identity is not None):
            raise ValueError("Cancel actions require exactly one order identity.")
        if is_cancel == (self.request is not None):
            raise ValueError("Submit actions require exactly one order request.")


@dataclass(frozen=True, slots=True)
class JournaledExitDispatch:
    dispatch_id: str
    action: ExitBrokerAction
    should_dispatch: bool
    intent_persisted: bool
    outbox_persisted: bool
    attempt_persisted: bool
    requires_lookup: bool = False
    compensation_required: bool = False
    # A replace whose lookup confirmed it never took effect (terminal).
    replace_not_applied: bool = False

    def __post_init__(self) -> None:
        try:
            parsed_dispatch_id = UUID(self.dispatch_id)
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError("dispatch_id must be a canonical UUID string.") from error
        if str(parsed_dispatch_id) != self.dispatch_id:
            raise ValueError("dispatch_id must be a canonical UUID string.")
        if self.should_dispatch and self.requires_lookup:
            raise ValueError("A dispatch cannot be both new and lookup-only.")
        if (self.should_dispatch or self.requires_lookup) and not all(
            (self.intent_persisted, self.outbox_persisted, self.attempt_persisted)
        ):
            raise ValueError("An actionable exit dispatch must be fully durable.")


@dataclass(frozen=True, slots=True)
class PaperExitBrokerSnapshot:
    observed_at: datetime
    complete: bool
    regular_session_open: bool
    symbol: str
    position_quantity: int
    available_long_quantity: int
    aggregate_open_sell_quantity: int
    entry_order: AlpacaPaperOrder | None
    protective_orders: tuple[AlpacaPaperOrder, ...]
    recent_orders: tuple[AlpacaPaperOrder, ...] = ()
    recent_fills: tuple[AlpacaPaperFill, ...] = ()


@dataclass(frozen=True, slots=True)
class PaperExitApplicationResult:
    exit: PaperExit
    status: ExitApplicationStatus
    discrepancy_codes: tuple[str, ...]
    broker_calls: int


@runtime_checkable
class PaperExitJournal(Protocol):
    """Persistence boundary; transition and derived actions commit atomically."""

    def journal_transition(
        self,
        *,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        actions: tuple[ExitBrokerAction, ...],
        recorded_at: datetime,
    ) -> tuple[JournaledExitDispatch, ...]: ...

    def mark_dispatch_sent(self, *, dispatch_id: str, sent_at: datetime) -> bool: ...

    def abandon_unsent_dispatch(
        self,
        *,
        dispatch_id: str,
        observed_at: datetime,
        reason_code: str,
    ) -> bool: ...

    def record_action_evidence(
        self,
        *,
        dispatch_id: str,
        evidence: ExitActionEvidence,
        recorded_at: datetime,
    ) -> None: ...

    def retire_rejected_dispatch(self, *, dispatch_id: str, observed_at: datetime) -> bool: ...

    def record_dispatch_outcome(
        self,
        *,
        dispatch_id: str,
        outcome: ExitDispatchOutcome,
        broker_order: AlpacaPaperOrder | None,
        recorded_at: datetime,
    ) -> None: ...

    def record_broker_observation(
        self,
        *,
        broker_order: AlpacaPaperOrder,
        observed_at: datetime,
    ) -> None: ...

    def record_broker_fill(
        self,
        *,
        broker_fill: AlpacaPaperFill,
        observed_at: datetime,
    ) -> None: ...

    def record_unrecorded_exit_discrepancy(
        self,
        *,
        plan: PaperTradePlan,
        journaled_exit: PaperExit,
        discrepancy_codes: tuple[str, ...],
        observed_at: datetime | None,
        detected_at: datetime,
    ) -> bool: ...


@runtime_checkable
class PaperExitCommandChainReader(Protocol):
    """Read one journaled command and its complete dispatch chain (PS-104)."""

    def full_exit_command_chain(
        self,
        *,
        plan: PaperTradePlan,
        command_id: str,
    ) -> tuple[PaperExitCommand, tuple[JournaledExitDispatch, ...]] | None: ...


class PaperExitBroker(Protocol):
    def submit_order(self, order: PaperOrderRequest) -> AlpacaPaperOrder: ...

    def cancel_order(self, broker_order_id: str) -> None: ...

    def get_order(self, broker_order_id: str) -> AlpacaPaperOrder: ...

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder: ...


@runtime_checkable
class PaperExitReplaceBroker(PaperExitBroker, Protocol):
    """A broker that can replace a working stop atomically (Alpaca PATCH)."""

    def replace_order(
        self, broker_order_id: str, order: PaperOrderRequest
    ) -> AlpacaPaperOrder: ...

    def get_order_replaced_by(
        self, broker_order_id: str
    ) -> tuple[AlpacaPaperOrder, str | None]: ...


class PaperExitActionRefresher(Protocol):
    def refresh_action_facts(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        now: datetime,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None: ...


@runtime_checkable
class PaperExitClosedRestoreRefresher(Protocol):
    """W-42 / PS-108: the same bounded broker read, also usable while closed.

    A closed read carries ``regular_session_open=False`` and never a quote; it
    may only ever authorize RESTORE_PRIOR_PROTECTION (see
    ``closed_session_command_allowed``).
    """

    def refresh_restore_facts(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        now: datetime,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None: ...


def closed_session_command_allowed(command: PaperExitCommand) -> bool:
    """PS-108: the only command a closed-session snapshot may ever journal or send.

    RESTORE_PRIOR_PROTECTION, a reduce-only GTC stop at the released stop's
    price, releasing nothing. Every other kind (market or DAY sells, cancels,
    runner raises) is refused while the regular session is closed.
    """
    return bool(
        command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
        and command.compensation is not None
        and command.reduce_only is True
        and command.required_protective_release_quantity == 0
        and isinstance(command.stop_price, Decimal)
        and command.stop_price == command.compensation.stop_price
    )


def closed_session_action_allowed(
    command: PaperExitCommand, action: ExitBrokerAction
) -> bool:
    """PS-108: the only broker action a closed-session snapshot may ever send."""
    request = action.request
    return bool(
        closed_session_command_allowed(command)
        and action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL
        and action.cancel_identity is None
        and request is not None
        and request.side is PaperOrderSide.SELL
        and request.order_type is PaperOrderType.STOP
        and request.time_in_force is PaperTimeInForce.GTC
        and request.limit_price is None
        and request.stop_price == command.stop_price
        and request.quantity == command.quantity
        and request.idempotency_key == command.idempotency_key
    )


class PaperExitApplicationWorkflow:
    """Apply one already-decided exit transition under fail-closed boundaries."""

    def __init__(
        self,
        *,
        journal: PaperExitJournal,
        broker: PaperExitBroker,
        clock: Callable[[], datetime] | None = None,
        action_refresher: PaperExitActionRefresher | None = None,
        sleep: Callable[[float], None] | None = None,
        stop_replace_enabled: bool = False,
    ) -> None:
        if not isinstance(stop_replace_enabled, bool):
            raise ValueError("stop_replace_enabled must be boolean.")
        if stop_replace_enabled and not isinstance(broker, PaperExitReplaceBroker):
            raise ValueError("Atomic stop replacement needs a broker that can replace orders.")
        self._journal = journal
        self._broker = broker
        # New runner-stop raises of one working stop use an atomic broker
        # replace. Persisted chains of either shape always recover.
        self._stop_replace_enabled = stop_replace_enabled
        self._sleep = sleep or time.sleep
        self._clock = clock or (lambda: datetime.now(UTC))
        self._action_refresher = action_refresher

    def record_broker_observations(
        self,
        *,
        broker_snapshot: PaperExitBrokerSnapshot,
        observed_at: datetime,
    ) -> tuple[str, ...]:
        """Persist complete typed broker facts before exit state derivation."""
        _require_aware(observed_at)
        if not broker_snapshot.complete or broker_snapshot.observed_at != observed_at:
            return ("EXIT_BROKER_OBSERVATION_SNAPSHOT_INCOMPLETE",)

        orders = (
            *((broker_snapshot.entry_order,) if broker_snapshot.entry_order is not None else ()),
            *broker_snapshot.protective_orders,
            *broker_snapshot.recent_orders,
        )
        unique: dict[tuple[str, str], AlpacaPaperOrder] = {}
        for order in orders:
            if order.symbol != broker_snapshot.symbol:
                return ("EXIT_BROKER_OBSERVATION_SYMBOL_MISMATCH",)
            key = (order.broker_order_id, order.client_order_id)
            previous = unique.get(key)
            if previous is not None and previous != order:
                return ("EXIT_BROKER_OBSERVATION_IDENTITY_CONFLICT",)
            unique[key] = order

        order_ids = {order.broker_order_id for order in unique.values()}
        unique_fills: dict[str, AlpacaPaperFill] = {}
        for fill in broker_snapshot.recent_fills:
            if (
                fill.symbol != broker_snapshot.symbol
                or fill.broker_order_id not in order_ids
                or fill.transaction_at.tzinfo is None
                or fill.transaction_at > observed_at
            ):
                return ("EXIT_BROKER_FILL_SNAPSHOT_INVALID",)
            previous_fill = unique_fills.get(fill.activity_id)
            if previous_fill is not None and previous_fill != fill:
                return ("EXIT_BROKER_FILL_IDENTITY_CONFLICT",)
            unique_fills[fill.activity_id] = fill

        try:
            for order in unique.values():
                self._journal.record_broker_observation(
                    broker_order=order,
                    observed_at=observed_at,
                )
            for fill in unique_fills.values():
                self._journal.record_broker_fill(
                    broker_fill=fill,
                    observed_at=observed_at,
                )
        except (RuntimeError, ValueError):
            return ("EXIT_BROKER_OBSERVATION_JOURNAL_FAILED",)
        return ()

    def apply(
        self,
        *,
        plan: PaperTradePlan,
        previous_exit: PaperExit,
        transition: PaperExitTransition,
        broker_snapshot: PaperExitBrokerSnapshot,
        gates: PaperExitApplicationGates,
        now: datetime,
    ) -> PaperExitApplicationResult:
        result = self._apply(
            plan=plan,
            previous_exit=previous_exit,
            transition=transition,
            broker_snapshot=broker_snapshot,
            gates=gates,
            now=now,
        )
        if (
            self._stop_replace_enabled
            and result.status is ExitApplicationStatus.APPLIED
            and result.broker_calls
            and len(transition.commands) == 1
            and transition.commands[0].kind is PaperExitCommandKind.RAISE_RUNNER_STOP
            and refused_replaces_counted(
                transition.exit,
                plan.exit_lifecycle.exit_policy,
                transition.commands[0].stop_price,
            )
            >= MAX_REFUSED_STOP_REPLACES
        ):
            # The bound is spent: this raise used cancel-then-submit. Say so.
            return replace(
                result,
                discrepancy_codes=tuple(
                    dict.fromkeys((*result.discrepancy_codes, EXIT_REPLACE_FALLBACK))
                ),
            )
        return result

    def _apply(
        self,
        *,
        plan: PaperTradePlan,
        previous_exit: PaperExit,
        transition: PaperExitTransition,
        broker_snapshot: PaperExitBrokerSnapshot,
        gates: PaperExitApplicationGates,
        now: datetime,
    ) -> PaperExitApplicationResult:
        _require_aware(now)
        if transition.commands and transition.commands[0].action_evidence is not None:
            command = transition.commands[0]
            if command.compensation is None and command.required_protective_release_quantity:
                stops = broker_snapshot.protective_orders
                if (
                    not stops
                    or len(stops) > 100
                    or stops[0].stop_price is None
                    or any(
                        s.stop_price != stops[0].stop_price
                        or s.filled_quantity != 0
                        or _whole(s.quantity) is None
                        for s in stops
                    )
                    or len({s.client_order_id for s in stops}) != len(stops)
                    or len({s.broker_order_id for s in stops}) != len(stops)
                ):
                    return self._blocked(previous_exit, "EXIT_COMPENSATION_UNAVAILABLE", 0)
                stop = stops[0]
                assert stop.stop_price is not None
                quantity = _whole(stop.quantity)
                if quantity is None:
                    return self._blocked(previous_exit, "EXIT_COMPENSATION_UNAVAILABLE", 0)
                command = replace(
                    command,
                    compensation=PriorProtection(
                        command.command_id,
                        stop.stop_price,
                        quantity,
                        stop.client_order_id,
                        stop.broker_order_id,
                        command.kind.value,
                        next(
                            (
                                r[1]
                                for r in previous_exit.restored_actions
                                if r[0] == command.kind.value
                            ),
                            command.command_id,
                        ),
                        tuple(
                            (s.client_order_id, s.broker_order_id, int(s.quantity))
                            for s in stops[1:]
                        ),
                    ),
                )
                transition = replace(transition, commands=(command,))
        codes = _application_codes(
            plan,
            previous_exit,
            transition,
            broker_snapshot,
            now,
            require_regular_session=bool(transition.commands),
            validate_current_command_capacity=True,
        )
        actions: tuple[ExitBrokerAction, ...] = ()
        # Legacy: every refusal of this exit counts (PS-088). v2: only this raise
        # episode's refusals count, so a new higher target gets a fresh bound.
        refusals = refused_replaces_counted(
            transition.exit,
            plan.exit_lifecycle.exit_policy,
            transition.commands[0].stop_price if transition.commands else None,
        )
        replace_stop = self._stop_replace_enabled and refusals < MAX_REFUSED_STOP_REPLACES
        if (
            not codes
            and transition.commands
            and replace_stop
            and refusals
            and _replace_retry_waits(transition.commands[0], broker_snapshot)
        ):
            # A retry after a refusal prefers another replace: wait (nothing
            # journaled or sent; the prior stop protects) until the one stop
            # is `new` again rather than open a cancel-then-submit gap.
            return self._blocked(previous_exit, EXIT_REPLACE_RETRY_WAITING, 0)
        if not codes and transition.commands:
            actions, action_codes = _actions_for(
                plan,
                transition.exit,
                transition.commands[0],
                broker_snapshot,
                replace_stop=replace_stop,
            )
            codes.extend(action_codes)
        if (
            not codes
            and transition.commands
            and broker_snapshot.regular_session_open is not True
            and not all(
                closed_session_action_allowed(transition.commands[0], action)
                for action in actions
            )
        ):
            # PS-108 (second assertion): nothing but the restore's one GTC stop is
            # ever journaled from a closed snapshot.
            codes.append(EXIT_CLOSED_SESSION_ACTION_REFUSED)
        if (
            not codes
            and transition.commands
            and transition.commands[0].kind is PaperExitCommandKind.RAISE_RUNNER_STOP
            and plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY
            and not (
                len(actions) == 1
                and actions[0].kind is ExitBrokerActionKind.REPLACE_STOP_SELL
            )
        ):
            # W-04 / PS-096: a v2 chandelier raise is only ever the broker's atomic
            # replace. When that is unavailable (replace capability off, several
            # stop legs, a stop not `new`, or the PS-088 refusal bound spent)
            # nothing is journaled or sent: the prior stop keeps protecting, the
            # time exit still runs, and the cycle escalates as BLOCKED.
            return self._blocked(
                previous_exit,
                EXIT_V2_REPLACE_REFUSALS_EXHAUSTED
                if refusals >= MAX_REFUSED_STOP_REPLACES
                else EXIT_V2_RAISE_REPLACE_UNAVAILABLE,
                0,
            )
        if codes:
            return self._quarantine(
                plan, transition.exit, codes, now, 0, replaces=previous_exit
            )

        dispatches = self._journal.journal_transition(
            plan=plan,
            transition=transition,
            actions=actions,
            recorded_at=now,
        )
        if tuple(item.action for item in dispatches) != actions:
            return self._quarantine(
                plan,
                transition.exit,
                ["JOURNALED_EXIT_ACTION_MISMATCH"],
                now,
                0,
                replaces=transition.exit,
            )
        if not actions:
            return PaperExitApplicationResult(transition.exit, ExitApplicationStatus.APPLIED, (), 0)
        if not gates.open:
            return PaperExitApplicationResult(
                transition.exit,
                ExitApplicationStatus.BLOCKED,
                ("PAPER_EXIT_APPLICATION_DISABLED",),
                0,
            )

        if transition.commands[0].action_evidence is not None:
            return self._run_versioned_dispatches(
                plan,
                transition,
                dispatches,
                gates=gates,
            )

        broker_calls = 0
        working_snapshot = broker_snapshot
        protective_cancel_confirmed = False
        for dispatch in dispatches:
            if not dispatch.should_dispatch and not dispatch.requires_lookup:
                continue
            ok, calls, code = self._apply_dispatch(dispatch, now)
            broker_calls += calls
            if not ok:
                if (
                    protective_cancel_confirmed
                    and dispatch.action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL
                    and code
                    in {
                        "EXIT_SUBMISSION_REJECTED",
                        "EXIT_SUBMISSION_CONFIRMED_REJECTED",
                    }
                ):
                    return self._apply_emergency_fallback(
                        plan=plan,
                        failed_transition=transition,
                        broker_snapshot=working_snapshot,
                        gates=gates,
                        now=now,
                        prior_broker_calls=broker_calls,
                    )
                if _dispatch_failure_requires_quarantine(code):
                    return self._quarantine(
                        plan,
                        transition.exit,
                        [code],
                        now,
                        broker_calls,
                        replaces=transition.exit,
                    )
                return self._blocked(transition.exit, code, broker_calls)
            if dispatch.action.kind is ExitBrokerActionKind.CANCEL_ORDER:
                identity = dispatch.action.cancel_identity
                assert identity is not None
                if identity.side is not PaperOrderSide.SELL:
                    continue
                updated_snapshot = _snapshot_after_confirmed_cancel(
                    working_snapshot,
                    identity,
                )
                if updated_snapshot is None:
                    return self._quarantine(
                        plan,
                        transition.exit,
                        ["CONFIRMED_CANCEL_NOT_IN_BROKER_SNAPSHOT"],
                        now,
                        broker_calls,
                        replaces=transition.exit,
                    )
                working_snapshot = updated_snapshot
                protective_cancel_confirmed = True
        return PaperExitApplicationResult(
            transition.exit, ExitApplicationStatus.APPLIED, (), broker_calls
        )

    def recover_action_evidence(
        self,
        *,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        gates: PaperExitApplicationGates,
    ) -> PaperExitApplicationResult:
        """Resume a versioned chain before price-dependent observation selection."""
        if len(transition.commands) != 1 or transition.commands[0].action_evidence is None:
            return self._blocked(transition.exit, "EXIT_ACTION_EVIDENCE_MISSING", 0)
        codes = _recovery_chain_codes(transition, dispatches)
        if codes:
            return self._blocked(transition.exit, codes[0], 0)
        if not gates.open:
            return self._blocked(transition.exit, "PAPER_EXIT_APPLICATION_DISABLED", 0)
        return self._run_versioned_dispatches(plan, transition, dispatches, gates=gates)

    def _run_versioned_dispatches(
        self,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        *,
        gates: PaperExitApplicationGates,
    ) -> PaperExitApplicationResult:
        command = transition.commands[0]
        template = command.action_evidence
        assert template is not None
        calls = 0
        protective_cancel_confirmed = False
        if any(item.compensation_required for item in dispatches):
            # Durable abandonment must not hide a sibling whose HTTP result is
            # still unknown. Resolve it before deriving replacement capacity.
            for item in dispatches:
                if item.requires_lookup:
                    ok, used, code = self._lookup_dispatch(item, self._clock())
                    calls += used
                    if not ok and code not in {
                        "EXIT_SUBMISSION_CONFIRMED_REJECTED",
                        "EXIT_SUBMISSION_TERMINAL_PARTIAL",
                    }:
                        return self._blocked(transition.exit, code, calls)
            return self._refresh_and_restore(plan, transition, dispatches, gates, calls)
        for dispatch in dispatches:
            if not dispatch.should_dispatch and not dispatch.requires_lookup:
                continue
            now = self._clock()
            if dispatch.requires_lookup:
                ok, used, code = self._lookup_dispatch(dispatch, now)
                calls += used
                if not ok:
                    if code in {
                        "EXIT_SUBMISSION_CONFIRMED_REJECTED",
                        "EXIT_SUBMISSION_TERMINAL_PARTIAL",
                    }:
                        return self._refresh_and_restore(plan, transition, dispatches, gates, calls)
                    return self._blocked(transition.exit, code, calls)
                # A lookup cannot fall through to a new action on unrefreshed facts.
                continue
            if self._action_refresher is None:
                return self._blocked(transition.exit, "EXIT_ACTION_REFRESH_UNAVAILABLE", calls)
            usable = self._usable_action_facts(
                plan,
                transition,
                now,
                attempts=(
                    _POST_CANCEL_REFRESH_ATTEMPTS
                    if protective_cancel_confirmed
                    and dispatch.action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL
                    else 1
                ),
            )
            if usable is None:
                return self._blocked(transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", calls)
            snapshot, quote, checked_at = usable
            if snapshot.regular_session_open is not True and not closed_session_action_allowed(
                command, dispatch.action
            ):
                # PS-108 (third assertion): a closed snapshot never sends a
                # non-restore action (no MARKET/DAY sell, no cancel, no raise).
                # Shares a confirmed cancel left without a stop get the released
                # stop back instead; the unsent sell is abandoned there.
                if (
                    command.kind is not PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
                    and command.compensation is not None
                    and _prior_stop_confirmed_absent(command.compensation, snapshot, dispatches)
                ):
                    return self._restore_prior_protection(
                        plan,
                        transition,
                        dispatches,
                        snapshot,
                        gates=gates,
                        prior_calls=calls,
                    )
                return self._blocked(transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", calls)
            evidence = replace(
                template,
                evaluated_at=checked_at,
                broker_observed_at=snapshot.observed_at,
                quote_at=None if quote is None else quote.quote_at,
                bid=None if quote is None else quote.bid,
                ask=None if quote is None else quote.ask,
                trade_at=None if quote is None else quote.trade_at,
                last_trade=None if quote is None else quote.last_trade,
            )
            codes = evidence.command_codes(
                command.kind.value,
                plan_decision_hash=plan.decision_hash,
                symbol=plan.symbol,
                now=checked_at,
                proposed_stop=command.stop_price,
            )
            if codes:
                if command.compensation is not None and _prior_stop_confirmed_absent(
                    command.compensation, snapshot, dispatches
                ):
                    return self._restore_prior_protection(
                        plan,
                        transition,
                        dispatches,
                        snapshot,
                        gates=gates,
                        prior_calls=calls,
                    )
                return self._blocked(transition.exit, "EXIT_REQUIRED_BLOCKED", calls)
            action = dispatch.action
            if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
                identity = action.cancel_identity
                assert identity is not None
                matches = tuple(
                    order
                    for order in snapshot.recent_orders
                    if order.broker_order_id == identity.broker_order_id
                )
                if len(matches) != 1 or not _order_matches_identity(matches[0], identity):
                    return self._blocked(transition.exit, "EXIT_CANCEL_IDENTITY_MISMATCH", calls)
            elif action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
                replace_code = _replace_fact_code(action, snapshot)
                if replace_code:
                    return self._blocked(transition.exit, replace_code, calls)
            else:
                request = action.request
                assert request is not None
                if (
                    request.quantity > snapshot.available_long_quantity
                    or request.quantity + snapshot.aggregate_open_sell_quantity
                    > snapshot.position_quantity
                ):
                    return self._blocked(transition.exit, "EXIT_FRESH_CAPACITY_UNAVAILABLE", calls)
                if command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION and (
                    command.compensation is None
                    or snapshot.position_quantity != transition.exit.last_broker_position_quantity
                    or request.quantity + snapshot.aggregate_open_sell_quantity
                    != snapshot.position_quantity
                    or request.stop_price != command.compensation.stop_price
                    or _confirmed_prior_orders(command.compensation, snapshot) is None
                ):
                    return self._blocked(
                        transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", calls
                    )
            self._journal.record_action_evidence(
                dispatch_id=dispatch.dispatch_id,
                evidence=evidence,
                recorded_at=checked_at,
            )
            if evidence.command_codes(
                command.kind.value,
                plan_decision_hash=plan.decision_hash,
                symbol=plan.symbol,
                now=self._clock(),
                proposed_stop=command.stop_price,
            ):
                if command.compensation is not None and _prior_stop_confirmed_absent(
                    command.compensation, snapshot, dispatches
                ):
                    return self._restore_prior_protection(
                        plan,
                        transition,
                        dispatches,
                        snapshot,
                        gates=gates,
                        prior_calls=calls,
                    )
                return self._blocked(transition.exit, "EXIT_REQUIRED_BLOCKED", calls)
            ok, used, code = self._apply_dispatch(
                dispatch,
                self._clock(),
                evidence=evidence,
                command=command,
            )
            calls += used
            if not ok:
                # A confirmed protective cancel followed by a deterministic
                # replacement rejection leaves the position uncovered.  The
                # compensation path is the only safe retry: ambiguous/SENT
                # outcomes remain lookup-only and never fall through here.
                if (
                    code
                    in {
                        "EXIT_SUBMISSION_REJECTED",
                        "EXIT_SUBMISSION_CONFIRMED_REJECTED",
                        "EXIT_EVIDENCE_EXPIRED_BEFORE_HTTP",
                        "EXIT_SUBMISSION_TERMINAL_PARTIAL",
                    }
                    and command.compensation is not None
                    and _prior_stop_confirmed_absent(command.compensation, snapshot, dispatches)
                ):
                    return self._refresh_and_restore(plan, transition, dispatches, gates, calls)
                return self._blocked(transition.exit, code, calls)
            if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
                identity = action.cancel_identity
                assert identity is not None
                protective_cancel_confirmed = protective_cancel_confirmed or (
                    identity.side is PaperOrderSide.SELL
                )
        return PaperExitApplicationResult(transition.exit, ExitApplicationStatus.APPLIED, (), calls)

    def _usable_action_facts(
        self,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        now: datetime,
        *,
        attempts: int,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None, datetime] | None:
        """One complete, current broker read; bounded read-only re-reads if asked.

        Every re-read applies the same completeness, session and age checks.
        Nothing is sent to the broker here; an order is never retried.
        """
        assert self._action_refresher is not None
        for attempt in range(attempts):
            if attempt:
                self._sleep(_POST_CANCEL_REFRESH_PAUSE_SECONDS)
                now = self._clock()
            refreshed = self._refresh_facts(plan, transition.exit, now, allow_closed=True)
            if refreshed is None:
                continue
            snapshot, quote = refreshed
            checked_at = self._clock()
            if (
                snapshot.complete
                and snapshot.symbol == plan.symbol
                and isinstance(snapshot.regular_session_open, bool)
                and (snapshot.regular_session_open or quote is None)
                and timedelta(0) <= checked_at - snapshot.observed_at <= _BROKER_FACT_MAX_AGE
            ):
                # A closed read is returned too; the caller lets it authorize
                # only RESTORE_PRIOR_PROTECTION (PS-108).
                return snapshot, quote, checked_at
        return None

    def _refresh_facts(
        self,
        plan: PaperTradePlan,
        exit: PaperExit,
        now: datetime,
        *,
        allow_closed: bool,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None:
        """The bounded broker read; the closed-capable form only where a restore may follow."""
        refresher = self._action_refresher
        assert refresher is not None
        if allow_closed and isinstance(refresher, PaperExitClosedRestoreRefresher):
            return refresher.refresh_restore_facts(plan=plan, exit=exit, now=now)
        return refresher.refresh_action_facts(plan=plan, exit=exit, now=now)

    def _refresh_and_restore(
        self,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        gates: PaperExitApplicationGates,
        calls: int,
    ) -> PaperExitApplicationResult:
        if self._action_refresher is None:
            return self._blocked(transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", calls)
        # PS-108: the restore may run while the regular session is closed.
        refreshed = self._refresh_facts(plan, transition.exit, self._clock(), allow_closed=True)
        if refreshed is None:
            return self._blocked(transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", calls)
        return self._restore_prior_protection(
            plan,
            transition,
            dispatches,
            refreshed[0],
            gates=gates,
            prior_calls=calls,
        )

    def restore_after_terminal_full_exit(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        gates: PaperExitApplicationGates,
    ) -> PaperExitApplicationResult:
        """PS-104: the in-session full-exit form of ``restore_after_terminal_exit_sell``."""
        if exit.phase is not PaperExitPhase.FULL_EXIT_PENDING:
            return self._blocked(exit, FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE, 0)
        return self.restore_after_terminal_exit_sell(plan=plan, exit=exit, gates=gates)

    def restore_after_terminal_exit_sell(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        gates: PaperExitApplicationGates,
        closed: bool = False,
    ) -> PaperExitApplicationResult:
        """PS-104 / W-42: give shares left by a terminal exit sell their stop back.

        The caller has seen this exit's acknowledged market sell (a full exit,
        or the FIRST_REDUCTION half-sell) end (rejected, canceled or expired,
        possibly after partial fills) with shares no stop covers and no working
        sell. The journaled command and its complete, settled action chain
        (stop cancel, any residual stop, then the market sell) supply the exact
        stop it released. The shared compensation path then re-reads the
        broker, re-verifies that the released stop is canceled, that the sell
        ended, that nothing else works and the remaining quantity, journals
        RESTORE_PRIOR_PROTECTION (deterministic key per original command, so
        at most once) and sends one GTC stop at the prior stop price for
        exactly the uncovered shares. Anything unusable fails closed with
        nothing sent. ``closed`` (PS-108) is the closed-session call: the same
        path, the broker read may be closed, and the restore is then the only
        command that read can authorize. A later regular-session cycle confirms
        the stop; a whole position then retries through the bounded
        ``:retry1`` authority, a partial one stays under review.
        """
        if not gates.open:
            return self._blocked(exit, "PAPER_EXIT_APPLICATION_DISABLED", 0)
        reader = self._journal
        try:
            chain = (
                reader.full_exit_command_chain(plan=plan, command_id=exit.pending_command_id)
                if isinstance(reader, PaperExitCommandChainReader)
                and exit.phase
                in {PaperExitPhase.FULL_EXIT_PENDING, PaperExitPhase.FIRST_REDUCTION_PENDING}
                and exit.pending_command_id is not None
                else None
            )
        except (RuntimeError, ValueError):
            chain = None
        if chain is None:
            return self._blocked(exit, FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE, 0)
        command, dispatches = chain
        actions = tuple(item.action for item in dispatches)
        if exit.phase is PaperExitPhase.FULL_EXIT_PENDING:
            kind_matches = (
                command.kind in _FULL_EXIT_KINDS
                and command.kind is exit.pending_full_exit_kind
                and command.quantity == exit.pending_full_exit_quantity
            )
        else:
            kind_matches = (
                command.kind is PaperExitCommandKind.FIRST_REDUCTION
                and exit.first_reduction_quantity is not None
                and command.quantity == exit.first_reduction_quantity
            )
        if (
            not kind_matches
            or command.command_id != exit.pending_command_id
            or command.compensation is None
            or command.compensation.original_command_id != command.command_id
            or (
                # W-42: the restore is the last confirmed stop, never another price.
                exit.previous_confirmed_stop is not None
                and command.compensation.stop_price != exit.previous_confirmed_stop
            )
            or command.action_evidence is None
            or not dispatches
            or any(item.should_dispatch or item.requires_lookup for item in dispatches)
            or any(action.command_id != command.command_id for action in actions)
            or actions[-1].kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL
            or actions[-1].action_id != command.command_id
            or not any(action.kind is ExitBrokerActionKind.CANCEL_ORDER for action in actions)
        ):
            return self._blocked(exit, FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE, 0)
        result = self._refresh_and_restore(
            plan, PaperExitTransition(exit, (command,)), dispatches, gates, 0
        )
        if (
            result.status is ExitApplicationStatus.APPLIED
            and result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
        ):
            restored_code = (
                CLOSED_SESSION_PROTECTION_RESTORED
                if closed
                else FULL_EXIT_TERMINAL_PROTECTION_RESTORED
            )
            return replace(
                result,
                discrepancy_codes=tuple(
                    dict.fromkeys((*result.discrepancy_codes, restored_code))
                ),
            )
        return result

    def _restore_prior_protection(
        self,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        snapshot: PaperExitBrokerSnapshot,
        *,
        gates: PaperExitApplicationGates,
        prior_calls: int,
    ) -> PaperExitApplicationResult:
        command = transition.commands[0]
        prior, template = command.compensation, command.action_evidence
        now = self._clock()
        if (
            prior is None
            or template is None
            or command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
            or not _prior_stop_confirmed_absent(prior, snapshot, dispatches)
            or not timedelta(0) <= now - snapshot.observed_at <= _BROKER_FACT_MAX_AGE
        ):
            return self._blocked(transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", prior_calls)
        for item in dispatches:
            if item.action.kind is ExitBrokerActionKind.CANCEL_ORDER and item.should_dispatch:
                identity = item.action.cancel_identity
                assert identity is not None
                # An earlier cancellation can succeed before later evidence
                # expires. Retain the still-working leg and retire its unsent cancel.
                if any(
                    order.broker_order_id == identity.broker_order_id
                    for order in snapshot.protective_orders
                ) and not self._journal.abandon_unsent_dispatch(
                    dispatch_id=item.dispatch_id,
                    observed_at=now,
                    reason_code="EXIT_ACTION_EVIDENCE_EXPIRED",
                ):
                    return self._blocked(
                        transition.exit, "EXIT_PROTECTION_RECOVERY_CRITICAL", prior_calls
                    )
            if item.action.kind is not ExitBrokerActionKind.CANCEL_ORDER:
                if item.action.request is not None and any(
                    _submitted_order_matches(item.action, order)
                    and order in snapshot.protective_orders
                    for order in snapshot.recent_orders
                ):
                    continue
                if _acknowledged_market_sell_ended(item, snapshot):
                    # PS-104: the broker already ended this acknowledged sell;
                    # nothing can still be sent or retired for it.
                    continue
                if not self._journal.abandon_unsent_dispatch(
                    dispatch_id=item.dispatch_id,
                    observed_at=now,
                    reason_code="EXIT_ACTION_EVIDENCE_EXPIRED",
                ) and not self._journal.retire_rejected_dispatch(
                    dispatch_id=item.dispatch_id,
                    observed_at=now,
                ):
                    return self._blocked(
                        transition.exit,
                        "EXIT_PROTECTION_RECOVERY_CRITICAL",
                        prior_calls,
                    )
        key = (
            f"paper-exit:{plan.decision_hash}:RESTORE_PRIOR_PROTECTION:"
            + sha256(prior.original_command_id.encode()).hexdigest()[:24]
        )
        evidence = replace(
            template,
            action=ExitEvidenceAction.RESTORE_PRIOR_PROTECTION,
            evaluated_at=now,
            broker_observed_at=snapshot.observed_at,
            quote_at=None,
            bid=None,
            ask=None,
            trade_at=None,
            last_trade=None,
        )
        restore = PaperExitCommand(
            client_order_id_for(key),
            key,
            PaperExitCommandKind.RESTORE_PRIOR_PROTECTION,
            plan.symbol,
            snapshot.available_long_quantity,
            True,
            stop_price=prior.stop_price,
            maximum_aggregate_sell_quantity=snapshot.position_quantity,
            action_evidence=evidence,
            compensation=prior,
        )
        restored = replace(
            transition.exit,
            phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
            pending_command_id=restore.command_id,
            pending_runner_stop=prior.stop_price,
            pending_full_exit_kind=None,
            pending_full_exit_quantity=None,
            last_broker_position_quantity=snapshot.position_quantity,
            last_observed_at=now,
            restore_context=prior,
        )
        if command.kind is PaperExitCommandKind.FIRST_REDUCTION:
            market_fills = sum(
                int(order.filled_quantity)
                for order in snapshot.recent_orders
                if any(
                    item.action.kind is ExitBrokerActionKind.SUBMIT_MARKET_SELL
                    and _submission_identity_matches(item.action, order)
                    for item in dispatches
                )
            )
            restored = replace(restored, first_reduction_filled_quantity=market_fills)
        result = self.apply(
            plan=plan,
            previous_exit=transition.exit,
            transition=PaperExitTransition(restored, (restore,)),
            broker_snapshot=snapshot,
            gates=gates,
            now=now,
        )
        return replace(result, broker_calls=result.broker_calls + prior_calls)

    def recover(
        self,
        *,
        plan: PaperTradePlan,
        previous_exit: PaperExit,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        broker_snapshot: PaperExitBrokerSnapshot,
        gates: PaperExitApplicationGates,
        now: datetime,
    ) -> PaperExitApplicationResult:
        """Resume one persisted full action chain without re-deriving old facts."""
        _require_aware(now)
        has_new_mutation = any(item.should_dispatch for item in dispatches)
        codes = _application_codes(
            plan,
            previous_exit,
            transition,
            broker_snapshot,
            now,
            require_regular_session=has_new_mutation,
            validate_current_command_capacity=False,
        )
        codes.extend(_recovery_chain_codes(transition, dispatches))
        if codes:
            # The recovered transition is already the latest journaled exit.
            return self._quarantine(
                plan, transition.exit, codes, now, 0, replaces=transition.exit
            )
        if (
            transition.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
            and len(dispatches) == 1
            and dispatches[0].replace_not_applied
            and dispatches[0].action.action_id == transition.exit.pending_command_id
        ):
            return self._release_refused_replace(
                plan, transition.exit, dispatches[0], broker_snapshot
            )
        if not gates.open:
            return PaperExitApplicationResult(
                transition.exit,
                ExitApplicationStatus.BLOCKED,
                ("PAPER_EXIT_APPLICATION_DISABLED",),
                0,
            )

        available = broker_snapshot.available_long_quantity
        open_sells = broker_snapshot.aggregate_open_sell_quantity
        open_broker_ids = {order.broker_order_id for order in broker_snapshot.protective_orders}
        open_client_ids = {order.client_order_id for order in broker_snapshot.protective_orders}
        broker_calls = 0
        for dispatch in dispatches:
            action = dispatch.action
            if not dispatch.should_dispatch and not dispatch.requires_lookup:
                continue
            request = action.request
            if action.kind is ExitBrokerActionKind.SUBMIT_MARKET_SELL and dispatch.should_dispatch:
                assert request is not None
                if (
                    request.quantity > available
                    or open_sells + request.quantity > broker_snapshot.position_quantity
                ):
                    return self._quarantine(
                        plan,
                        transition.exit,
                        ["RECOVERED_EXIT_SELL_EXCEEDS_CURRENT_CAPACITY"],
                        now,
                        broker_calls,
                        replaces=transition.exit,
                    )
            if action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL and dispatch.should_dispatch:
                assert request is not None
                if request.quantity > available:
                    return self._quarantine(
                        plan,
                        transition.exit,
                        ["RECOVERED_STOP_EXCEEDS_CURRENT_CAPACITY"],
                        now,
                        broker_calls,
                        replaces=transition.exit,
                    )

            ok, calls, code = self._apply_dispatch(dispatch, now)
            broker_calls += calls
            if not ok:
                if action.kind is not ExitBrokerActionKind.CANCEL_ORDER and code in {
                    "EXIT_SUBMISSION_REJECTED",
                    "EXIT_SUBMISSION_CONFIRMED_ABSENT",
                    "EXIT_SUBMISSION_CONFIRMED_REJECTED",
                }:
                    return self._apply_emergency_fallback(
                        plan=plan,
                        failed_transition=transition,
                        broker_snapshot=broker_snapshot,
                        gates=gates,
                        now=now,
                        prior_broker_calls=broker_calls,
                    )
                if _dispatch_failure_requires_quarantine(code):
                    return self._quarantine(
                        plan,
                        transition.exit,
                        [code],
                        now,
                        broker_calls,
                        replaces=transition.exit,
                    )
                return self._blocked(transition.exit, code, broker_calls)
            if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
                identity = action.cancel_identity
                assert identity is not None
                if identity.broker_order_id in open_broker_ids:
                    remaining = identity.quantity - identity.filled_quantity
                    available += remaining
                    open_sells -= remaining
                    open_broker_ids.remove(identity.broker_order_id)
                    open_client_ids.discard(identity.client_order_id)
            elif action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL:
                assert request is not None
                expected_client_id = client_order_id_for(request.idempotency_key)
                if expected_client_id not in open_client_ids:
                    available -= request.quantity
                    open_sells += request.quantity
                    open_client_ids.add(expected_client_id)
        return PaperExitApplicationResult(
            transition.exit, ExitApplicationStatus.APPLIED, (), broker_calls
        )

    def _release_refused_replace(
        self,
        plan: PaperTradePlan,
        exit: PaperExit,
        dispatch: JournaledExitDispatch,
        snapshot: PaperExitBrokerSnapshot,
    ) -> PaperExitApplicationResult:
        """End a refused raise so a later cycle may retry it (PS-088).

        Only while the prior stop is confirmed still working, unchanged and
        alone over the whole position: then RUNNER_STOP_PENDING returns to
        RUNNER with the refusal counted (no broker call). The next raise gets a
        fresh command identity. Anything else (the stop filled, moved or a
        second stop) is left to the exit state machine on the same facts.
        """
        identity = dispatch.action.cancel_identity
        assert identity is not None
        stops = snapshot.protective_orders
        if not (
            len(stops) == 1
            and _order_matches_identity(stops[0], identity)
            and _status(stops[0].status) is AlpacaOrderStatusClass.WORKING
            and snapshot.position_quantity == identity.quantity
            and snapshot.aggregate_open_sell_quantity == identity.quantity
            and identity.stop_price == exit.previous_confirmed_stop
        ):
            return PaperExitApplicationResult(exit, ExitApplicationStatus.APPLIED, (), 0)
        v2 = plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY
        count = (
            refused_replaces_counted(
                exit, plan.exit_lifecycle.exit_policy, exit.pending_runner_stop
            )
            + 1
        )
        if (
            count > MAX_REFUSED_STOP_REPLACES
            or (v2 and exit.pending_runner_stop is None)
            or exit.last_observed_at is None
            or snapshot.observed_at <= exit.last_observed_at
        ):
            return self._blocked(exit, refused_replace_code(count - 1), 0)
        released = replace(
            exit,
            phase=PaperExitPhase.RUNNER,
            pending_runner_stop=None,
            pending_command_id=None,
            refused_stop_replaces=(*exit.refused_stop_replaces, dispatch.action.action_id),
            # v2: remember the refused level, so the bound applies per raise episode.
            refused_stop_targets=(
                (*exit.refused_stop_targets, exit.pending_runner_stop)
                if v2 and exit.pending_runner_stop is not None
                else exit.refused_stop_targets
            ),
            last_broker_position_quantity=snapshot.position_quantity,
            last_observed_at=snapshot.observed_at,
        )
        self._journal.journal_transition(
            plan=plan,
            transition=PaperExitTransition(released),
            actions=(),
            recorded_at=snapshot.observed_at,
        )
        # BLOCKED for this cycle: the retry is decided on the next observation.
        return PaperExitApplicationResult(
            released, ExitApplicationStatus.BLOCKED, (refused_replace_code(count),), 0
        )

    def _apply_emergency_fallback(
        self,
        *,
        plan: PaperTradePlan,
        failed_transition: PaperExitTransition,
        broker_snapshot: PaperExitBrokerSnapshot,
        gates: PaperExitApplicationGates,
        now: datetime,
        prior_broker_calls: int,
    ) -> PaperExitApplicationResult:
        """Durably close a position whose replacement protection is confirmed absent."""
        failed_command = failed_transition.commands[0]
        if failed_command.kind is PaperExitCommandKind.EMERGENCY_EXIT:
            return self._blocked(
                failed_transition.exit,
                "EMERGENCY_EXIT_SUBMISSION_UNRESOLVED",
                prior_broker_calls,
            )
        fallback = _emergency_exit_transition(
            failed_transition.exit,
            broker_snapshot,
        )
        if fallback is None:
            return self._blocked(
                failed_transition.exit,
                "EMERGENCY_EXIT_FRESH_CAPACITY_UNAVAILABLE",
                prior_broker_calls,
            )
        codes = _application_codes(
            plan,
            failed_transition.exit,
            fallback,
            broker_snapshot,
            now,
            require_regular_session=True,
            validate_current_command_capacity=True,
        )
        actions: tuple[ExitBrokerAction, ...] = ()
        if not codes:
            actions, action_codes = _actions_for(
                plan,
                fallback.exit,
                fallback.commands[0],
                broker_snapshot,
            )
            codes.extend(action_codes)
        if codes:
            return self._blocked(
                failed_transition.exit,
                codes[0],
                prior_broker_calls,
            )
        dispatches = self._journal.journal_transition(
            plan=plan,
            transition=fallback,
            actions=actions,
            recorded_at=now,
        )
        if tuple(item.action for item in dispatches) != actions:
            return self._quarantine(
                plan,
                fallback.exit,
                ["JOURNALED_EMERGENCY_EXIT_ACTION_MISMATCH"],
                now,
                prior_broker_calls,
                replaces=fallback.exit,
            )
        broker_calls = prior_broker_calls
        for dispatch in dispatches:
            if not dispatch.should_dispatch and not dispatch.requires_lookup:
                continue
            ok, calls, code = self._apply_dispatch(dispatch, now)
            broker_calls += calls
            if not ok:
                return self._blocked(fallback.exit, code, broker_calls)
        return PaperExitApplicationResult(
            fallback.exit,
            ExitApplicationStatus.APPLIED,
            ("PROTECTIVE_REPLACEMENT_FAILED_EMERGENCY_EXIT",),
            broker_calls,
        )

    def _apply_dispatch(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
        *,
        evidence: ExitActionEvidence | None = None,
        command: PaperExitCommand | None = None,
    ) -> tuple[bool, int, str]:
        if dispatch.requires_lookup:
            return self._lookup_dispatch(dispatch, now)
        if (
            dispatch.action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
            and not isinstance(self._broker, PaperExitReplaceBroker)
        ):
            # Never cross SENT for an action this broker cannot perform.
            return False, 0, "EXIT_REPLACE_UNSUPPORTED"
        if not self._journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now):
            return self._lookup_dispatch(dispatch, now)
        if evidence is not None:
            assert command is not None
            checked_at = self._clock()
            if evidence.command_codes(
                command.kind.value,
                plan_decision_hash=evidence.plan_decision_hash,
                symbol=command.symbol,
                now=checked_at,
                proposed_stop=command.stop_price,
            ):
                # We know no HTTP call occurred. Preserve that durable rejection;
                # restart must never interpret an expired authorization as SENT authority.
                self._journal.record_dispatch_outcome(
                    dispatch_id=dispatch.dispatch_id,
                    outcome=ExitDispatchOutcome.REJECTED,
                    broker_order=None,
                    recorded_at=checked_at,
                )
                return False, 0, "EXIT_EVIDENCE_EXPIRED_BEFORE_HTTP"
        action = dispatch.action
        if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
            return self._cancel_then_confirm(dispatch, now)
        if action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
            return self._replace_then_confirm(dispatch, now)
        assert action.request is not None
        try:
            order = self._broker.submit_order(action.request)
        except AlpacaPaperAmbiguousSubmission:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            ok, calls, code = self._lookup_dispatch(dispatch, now)
            return ok, calls + 1, code
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.REJECTED,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_REJECTED"
        if not _submitted_order_matches(action, order):
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_RESPONSE_MISMATCH"
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=ExitDispatchOutcome.ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        return True, 1, ""

    def _cancel_then_confirm(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
    ) -> tuple[bool, int, str]:
        identity = dispatch.action.cancel_identity
        assert identity is not None
        try:
            self._broker.cancel_order(identity.broker_order_id)
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            return self._confirm_cancel(dispatch, now, prior_calls=1)
        return self._confirm_cancel(dispatch, now, prior_calls=1)

    def _confirm_cancel(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
        *,
        prior_calls: int,
    ) -> tuple[bool, int, str]:
        identity = dispatch.action.cancel_identity
        assert identity is not None
        try:
            order = self._broker.get_order(identity.broker_order_id)
        except AlpacaPaperOrderNotFound:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT,
                broker_order=None,
                recorded_at=now,
            )
            return True, prior_calls + 1, ""
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return False, prior_calls + 1, "EXIT_CANCEL_CONFIRMATION_UNKNOWN"
        if not _order_matches_identity(order, identity):
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return False, prior_calls + 1, "EXIT_CANCEL_IDENTITY_MISMATCH"
        status = _status(order.status)
        if status not in {
            AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            AlpacaOrderStatusClass.REPLACED,
        }:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=order,
                recorded_at=now,
            )
            return False, prior_calls + 1, "EXIT_CANCEL_NOT_TERMINAL"
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        return True, prior_calls + 1, ""

    def _lookup_dispatch(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
    ) -> tuple[bool, int, str]:
        action = dispatch.action
        if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
            return self._confirm_cancel(dispatch, now, prior_calls=0)
        if action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
            return self._lookup_replace(dispatch, now)
        assert action.request is not None
        expected_client_id = client_order_id_for(action.request.idempotency_key)
        try:
            order = self._broker.get_order_by_client_order_id(expected_client_id)
        except AlpacaPaperOrderNotFound:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_CONFIRMED_ABSENT"
        except AlpacaPaperError:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_LOOKUP_UNKNOWN"
        if not _submitted_order_matches(action, order):
            if (
                _submission_identity_matches(action, order)
                and _status(order.status) is AlpacaOrderStatusClass.TERMINAL_UNFILLED
            ):
                partial = (
                    order.status.lower() in {"canceled", "expired"}
                    and Decimal(0) < order.filled_quantity < order.quantity
                    and action.kind is ExitBrokerActionKind.SUBMIT_MARKET_SELL
                )
                if order.filled_quantity != 0 and not partial:
                    return False, 1, "EXIT_SUBMISSION_LOOKUP_MISMATCH"
                self._journal.record_dispatch_outcome(
                    dispatch_id=dispatch.dispatch_id,
                    outcome=(
                        ExitDispatchOutcome.LOOKUP_TERMINAL_PARTIAL
                        if partial
                        else ExitDispatchOutcome.LOOKUP_CONFIRMED_REJECTED
                    ),
                    broker_order=order,
                    recorded_at=now,
                )
                return (
                    False,
                    1,
                    (
                        "EXIT_SUBMISSION_TERMINAL_PARTIAL"
                        if partial
                        else "EXIT_SUBMISSION_CONFIRMED_REJECTED"
                    ),
                )
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_LOOKUP_MISMATCH"
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        return True, 1, ""

    def _replace_then_confirm(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
    ) -> tuple[bool, int, str]:
        """One PATCH after the durable SENT boundary; any doubt resolves by lookup."""
        broker = self._broker
        assert isinstance(broker, PaperExitReplaceBroker)
        action = dispatch.action
        identity, request = action.cancel_identity, action.request
        assert identity is not None and request is not None
        try:
            order = broker.replace_order(identity.broker_order_id, request)
        except AlpacaPaperAmbiguousSubmission:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            ok, calls, code = self._lookup_replace(dispatch, now)
            return ok, calls + 1, code
        except AlpacaPaperError:
            # Definitive refusal (e.g. the stop already filled or is not
            # replaceable). Fail closed: confirm by lookup that no replacement
            # works and read the prior stop back; it stays as it is.
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.REJECTED,
                broker_order=None,
                recorded_at=now,
            )
            ok, calls, code = self._lookup_replace(dispatch, now)
            return ok, calls + 1, code
        if not _submitted_order_matches(action, order):
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.UNKNOWN,
                broker_order=None,
                recorded_at=now,
            )
            return False, 1, "EXIT_SUBMISSION_RESPONSE_MISMATCH"
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=ExitDispatchOutcome.ACKNOWLEDGED,
            broker_order=order,
            recorded_at=now,
        )
        return True, 1, ""

    def _lookup_replace(
        self,
        dispatch: JournaledExitDispatch,
        now: datetime,
    ) -> tuple[bool, int, str]:
        """Resolve a replace by reading both orders; never send it again.

        The replacement (deterministic client ID) and the replaced order (its
        status and ``replaced_by``) must agree. A replacement linked to the
        replaced order is acknowledged. No replacement while the prior order is
        not ``replaced`` is a replace that did not happen: the prior stop
        (working, or already filled) is kept and the dispatch ends. Anything
        else (pending, unreadable, or two working stops) stays unresolved or is
        a mismatch.
        """
        broker = self._broker
        if not isinstance(broker, PaperExitReplaceBroker):
            return False, 0, "EXIT_REPLACE_UNSUPPORTED"
        action = dispatch.action
        identity, request = action.cancel_identity, action.request
        assert identity is not None and request is not None
        calls = 1

        def unresolved(code: str) -> tuple[bool, int, str]:
            self._journal.record_dispatch_outcome(
                dispatch_id=dispatch.dispatch_id,
                outcome=ExitDispatchOutcome.LOOKUP_UNRESOLVED,
                broker_order=None,
                recorded_at=now,
            )
            return False, calls, code

        replacement: AlpacaPaperOrder | None
        try:
            replacement = broker.get_order_by_client_order_id(
                client_order_id_for(request.idempotency_key)
            )
        except AlpacaPaperOrderNotFound:
            replacement = None
        except AlpacaPaperError:
            return unresolved("EXIT_SUBMISSION_LOOKUP_UNKNOWN")
        calls += 1
        try:
            prior, replaced_by = broker.get_order_replaced_by(identity.broker_order_id)
        except AlpacaPaperError:
            return unresolved("EXIT_REPLACE_LOOKUP_UNKNOWN")
        if not _replaced_order_identity_matches(prior, identity):
            return unresolved("EXIT_SUBMISSION_LOOKUP_MISMATCH")
        prior_status = _status(prior.status)
        if replacement is not None:
            linked = (
                prior_status is AlpacaOrderStatusClass.REPLACED
                and replaced_by == replacement.broker_order_id
            )
            if _submitted_order_matches(action, replacement):
                if not linked and prior_status is not AlpacaOrderStatusClass.REPLACE_PENDING:
                    # Two working sell stops, or a replacement not linked to
                    # the order it replaces: never accept it.
                    return unresolved("EXIT_SUBMISSION_LOOKUP_MISMATCH")
            elif not (
                _submission_identity_matches(action, replacement)
                and _status(replacement.status) is AlpacaOrderStatusClass.TERMINAL_UNFILLED
                and replacement.filled_quantity == 0
            ):
                return unresolved("EXIT_SUBMISSION_LOOKUP_MISMATCH")
            elif not linked:
                replacement = None  # Created, then refused: the replace did not happen.
            if replacement is not None:
                # The replace happened; later facts (fills, a terminal
                # replacement) are the exit state machine's to judge.
                self._journal.record_dispatch_outcome(
                    dispatch_id=dispatch.dispatch_id,
                    outcome=ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED,
                    broker_order=replacement,
                    recorded_at=now,
                )
                return True, calls, ""
        if prior_status in {
            AlpacaOrderStatusClass.REPLACE_PENDING,
            AlpacaOrderStatusClass.CANCEL_PENDING,
        }:
            return unresolved("EXIT_REPLACE_PENDING")
        if prior_status not in {
            AlpacaOrderStatusClass.WORKING,
            AlpacaOrderStatusClass.PARTIALLY_FILLED,
            AlpacaOrderStatusClass.FILLED,
            AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        }:
            # `replaced` without its replacement, or an unclassifiable status.
            return unresolved("EXIT_SUBMISSION_LOOKUP_MISMATCH")
        self._journal.record_dispatch_outcome(
            dispatch_id=dispatch.dispatch_id,
            outcome=ExitDispatchOutcome.REPLACE_NOT_APPLIED,
            broker_order=prior,
            recorded_at=now,
        )
        return False, calls, "EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT"

    @staticmethod
    def _blocked(
        exit: PaperExit,
        code: str,
        broker_calls: int,
    ) -> PaperExitApplicationResult:
        return PaperExitApplicationResult(
            exit,
            ExitApplicationStatus.BLOCKED,
            (code,),
            broker_calls,
        )

    def _quarantine(
        self,
        plan: PaperTradePlan,
        exit: PaperExit,
        codes: list[str],
        now: datetime,
        broker_calls: int,
        *,
        replaces: PaperExit,
    ) -> PaperExitApplicationResult:
        """Quarantine against ``replaces``, the latest journaled exit."""
        if not _observation_advances(replaces, exit):
            # The discrepancy was derived without a newer observation than the
            # journaled exit: a state-machine quarantine keeps the prior
            # observation time, and a discrepancy found after a transition was
            # journaled (dispatch/lookup mismatch) re-uses that transition's
            # time. The append-only journal rejects such an event, so nothing
            # is written: the exit stays as journaled, nothing more is
            # dispatched, the cycle is unstable (no new entries) and the codes
            # stay visible. The next cycle re-observes and re-decides.
            added = tuple(
                code for code in exit.discrepancy_codes if code not in replaces.discrepancy_codes
            )
            found = tuple(dict.fromkeys((*added, *codes)))
            # The exit journal's rule stays: it is not written. A separate
            # append-only audit row keeps durable evidence, one per plan, code
            # set and observation however many cycles repeat it.
            try:
                audited = self._journal.record_unrecorded_exit_discrepancy(
                    plan=plan,
                    journaled_exit=replaces,
                    discrepancy_codes=found,
                    observed_at=exit.last_observed_at,
                    detected_at=now,
                )
            except (RuntimeError, ValueError):
                audited = False
            return PaperExitApplicationResult(
                replaces,
                ExitApplicationStatus.BLOCKED,
                tuple(
                    dict.fromkeys(
                        (
                            *found,
                            EXIT_DISCREPANCY_NOT_RECORDED,
                            *(() if audited else (EXIT_DISCREPANCY_AUDIT_FAILED,)),
                        )
                    )
                ),
                broker_calls,
            )
        merged = tuple(dict.fromkeys((*exit.discrepancy_codes, *codes)))
        quarantined = replace(
            exit,
            phase=PaperExitPhase.QUARANTINED,
            discrepancy_codes=merged,
        )
        self._journal.journal_transition(
            plan=plan,
            transition=PaperExitTransition(quarantined, (), tuple(codes)),
            actions=(),
            recorded_at=now,
        )
        return PaperExitApplicationResult(
            quarantined,
            ExitApplicationStatus.QUARANTINED,
            tuple(codes),
            broker_calls,
        )


def _observation_advances(journaled: PaperExit, exit: PaperExit) -> bool:
    """Mirror the journal's monotonic-observation rule for a quarantine event."""
    previous = journaled.last_observed_at
    current = exit.last_observed_at
    return previous is None or current is None or current > previous


def _application_codes(
    plan: PaperTradePlan,
    previous_exit: PaperExit,
    transition: PaperExitTransition,
    snapshot: PaperExitBrokerSnapshot,
    now: datetime,
    *,
    require_regular_session: bool,
    validate_current_command_capacity: bool,
) -> list[str]:
    codes: list[str] = []
    exit = transition.exit
    codes.extend(_predecessor_codes(plan, previous_exit, transition))
    if (
        previous_exit.phase is PaperExitPhase.QUARANTINED
        and exit.phase is not PaperExitPhase.QUARANTINED
    ):
        codes.extend(_initial_protection_recovery_codes(plan, transition, snapshot))
    if (
        exit.plan_decision_hash != plan.decision_hash
        or exit.setup_key != plan.setup_key
        or exit.symbol != plan.symbol
        or snapshot.symbol != plan.symbol
    ):
        codes.append("EXIT_APPLICATION_BINDING_MISMATCH")
    if not snapshot.complete:
        codes.append("EXIT_BROKER_SNAPSHOT_INCOMPLETE")
    if not all(
        isinstance(value, bool)
        for value in (
            snapshot.complete,
            snapshot.regular_session_open,
        )
    ):
        codes.append("EXIT_BROKER_SNAPSHOT_FLAG_INVALID")
    if (
        snapshot.regular_session_open is not True
        and require_regular_session
        and not (
            len(transition.commands) == 1
            and closed_session_command_allowed(transition.commands[0])
            and exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
        )
    ):
        # PS-064 as amended by PS-108: a closed snapshot authorizes no command
        # except the journaled RESTORE_PRIOR_PROTECTION GTC stop.
        codes.append("EXIT_REGULAR_SESSION_CLOSED")
    snapshot_time_valid = (
        isinstance(snapshot.observed_at, datetime)
        and snapshot.observed_at.tzinfo is not None
        and snapshot.observed_at.utcoffset() is not None
    )
    if not snapshot_time_valid or not (
        0 <= (now - snapshot.observed_at).total_seconds() <= _BROKER_FACT_MAX_AGE.total_seconds()
    ):
        codes.append("EXIT_BROKER_SNAPSHOT_STALE")
    quantities = (
        snapshot.position_quantity,
        snapshot.available_long_quantity,
        snapshot.aggregate_open_sell_quantity,
    )
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in quantities
    ):
        codes.append("EXIT_BROKER_QUANTITY_INVALID")
    elif (
        snapshot.available_long_quantity > snapshot.position_quantity
        or snapshot.aggregate_open_sell_quantity > snapshot.position_quantity
        or snapshot.available_long_quantity + snapshot.aggregate_open_sell_quantity
        > snapshot.position_quantity
    ):
        codes.append("EXIT_BROKER_CAPACITY_INCONSISTENT")
    if transition.discrepancy_codes or exit.phase is PaperExitPhase.QUARANTINED:
        codes.append("EXIT_TRANSITION_NOT_ACTIONABLE")
    if len(transition.commands) > 1:
        codes.append("MULTIPLE_EXIT_COMMANDS_UNSUPPORTED")
    if transition.commands:
        codes.extend(
            _command_codes(
                plan,
                transition.exit,
                transition.commands[0],
                snapshot,
                validate_current_capacity=validate_current_command_capacity,
            )
        )
    return list(dict.fromkeys(codes))


def _initial_protection_recovery_codes(
    plan: PaperTradePlan,
    transition: PaperExitTransition,
    snapshot: PaperExitBrokerSnapshot,
) -> list[str]:
    entry = snapshot.entry_order
    quantity = transition.exit.frozen_entry_quantity
    if (
        entry is None
        or entry.client_order_id != transition.exit.entry_client_order_id
        or entry.symbol != plan.symbol
        or entry.side is not PaperOrderSide.BUY
        or entry.order_type != PaperOrderType.LIMIT.value
        or entry.time_in_force != PaperTimeInForce.DAY.value
        or entry.quantity != plan.quantity
        or entry.filled_quantity != quantity
        or _status(entry.status)
        not in {AlpacaOrderStatusClass.FILLED, AlpacaOrderStatusClass.TERMINAL_UNFILLED}
        or snapshot.position_quantity != quantity
        or snapshot.aggregate_open_sell_quantity != quantity
        or snapshot.available_long_quantity != 0
    ):
        return ["INITIAL_PROTECTION_RECOVERY_BROKER_MISMATCH"]
    stops = snapshot.protective_orders
    expected_stop_ids = {
        client_order_id_for(f"protect:{entry.client_order_id}:{filled}")
        for filled in range(1, quantity + 1)
    }
    if (
        not stops
        or len({order.broker_order_id for order in stops}) != len(stops)
        or len({order.client_order_id for order in stops}) != len(stops)
        or any(
            order.symbol != plan.symbol
            or order.client_order_id not in expected_stop_ids
            or order.side is not PaperOrderSide.SELL
            or order.order_type != PaperOrderType.STOP.value
            or order.time_in_force != PaperTimeInForce.GTC.value
            or order.stop_price != plan.initial_stop
            or order.filled_quantity != 0
            or _whole(order.quantity) is None
            or _status(order.status) is not AlpacaOrderStatusClass.WORKING
            for order in stops
        )
        or sum((order.quantity for order in stops), Decimal(0)) != quantity
    ):
        return ["INITIAL_PROTECTION_RECOVERY_PROTECTION_MISMATCH"]
    fills = tuple(
        sorted(
            (
                (fill.activity_id, int(fill.quantity), fill.price, fill.transaction_at)
                for fill in snapshot.recent_fills
                if fill.broker_order_id == entry.broker_order_id
                and fill.symbol == plan.symbol
                and fill.side is PaperOrderSide.BUY
                and _whole(fill.quantity) is not None
            ),
            key=lambda row: (row[3], row[0]),
        )
    )
    expected = tuple(
        (fill.fill_id, fill.quantity, fill.price, fill.filled_at)
        for fill in transition.exit.frozen_entry_fills
    )
    if fills != expected:
        return ["INITIAL_PROTECTION_RECOVERY_FILLS_MISMATCH"]
    return []


def _dispatch_failure_requires_quarantine(code: str) -> bool:
    return code in {
        "EXIT_CANCEL_IDENTITY_MISMATCH",
        "EXIT_SUBMISSION_RESPONSE_MISMATCH",
        "EXIT_SUBMISSION_LOOKUP_MISMATCH",
    }


def _predecessor_codes(
    plan: PaperTradePlan,
    previous: PaperExit,
    transition: PaperExitTransition,
) -> list[str]:
    current = transition.exit
    expected_entry_id = client_order_id_for(f"paper-entry:{plan.decision_hash}")
    if (
        previous.setup_key != plan.setup_key
        or previous.plan_decision_hash != plan.decision_hash
        or previous.symbol != plan.symbol
        or previous.entry_client_order_id != expected_entry_id
        or current.entry_client_order_id != expected_entry_id
    ):
        return ["EXIT_PREDECESSOR_BINDING_MISMATCH"]
    allowed = {
        PaperExitPhase.AWAITING_ENTRY_TERMINAL: {
            PaperExitPhase.AWAITING_ENTRY_TERMINAL,
            PaperExitPhase.ENTRY_CANCEL_PENDING,
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.ENTRY_CANCEL_PENDING: {
            PaperExitPhase.ENTRY_CANCEL_PENDING,
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.INITIAL_PROTECTION: {
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.FIRST_REDUCTION_PENDING: {
            PaperExitPhase.PROTECTION_RESTORE_PENDING,
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.RUNNER: {
            PaperExitPhase.RUNNER,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.RUNNER_STOP_PENDING: {
            PaperExitPhase.PROTECTION_RESTORE_PENDING,
            PaperExitPhase.RUNNER_STOP_PENDING,
            PaperExitPhase.RUNNER,
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.FULL_EXIT_PENDING: {
            PaperExitPhase.FULL_EXIT_PENDING,
            PaperExitPhase.PROTECTION_RESTORE_PENDING,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.PROTECTIVE_EXIT_PENDING: {
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.PROTECTION_RESTORE_PENDING: {
            PaperExitPhase.PROTECTION_RESTORE_PENDING,
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.RUNNER,
            PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.CLOSED,
            PaperExitPhase.QUARANTINED,
        },
        PaperExitPhase.CLOSED: {PaperExitPhase.CLOSED},
        PaperExitPhase.QUARANTINED: {PaperExitPhase.QUARANTINED},
    }
    codes: list[str] = []
    if current.phase not in allowed[previous.phase] and not (
        initial_protection_recovery_transition(previous, plan, transition)
    ):
        codes.append("EXIT_PREDECESSOR_PHASE_MISMATCH")
    if previous.frozen_entry_fills and (current.frozen_entry_fills != previous.frozen_entry_fills):
        codes.append("EXIT_PREDECESSOR_FROZEN_FILLS_CHANGED")
    if (
        previous.last_observed_at is not None
        and current.last_observed_at is not None
        and (
            current.last_observed_at < previous.last_observed_at
            or (
                current.last_observed_at == previous.last_observed_at
                and not _same_observation_emergency_fallback(previous, transition)
                and not (
                    current.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
                    and len(transition.commands) == 1
                    and transition.commands[0].compensation is not None
                    and transition.commands[0].compensation.original_command_id
                    == previous.pending_command_id
                )
            )
        )
    ):
        codes.append("EXIT_PREDECESSOR_OBSERVATION_NOT_ADVANCED")
    return codes


def _same_observation_emergency_fallback(
    previous: PaperExit,
    transition: PaperExitTransition,
) -> bool:
    return (
        previous.phase
        in {
            PaperExitPhase.FIRST_REDUCTION_PENDING,
            PaperExitPhase.RUNNER_STOP_PENDING,
        }
        and transition.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
        and len(transition.commands) == 1
        and transition.commands[0].kind is PaperExitCommandKind.EMERGENCY_EXIT
        and transition.exit.pending_command_id == transition.commands[0].command_id
    )


def _recovery_chain_codes(
    transition: PaperExitTransition,
    dispatches: tuple[JournaledExitDispatch, ...],
) -> list[str]:
    exit = transition.exit
    if not dispatches:
        return ["RECOVERED_EXIT_ACTION_CHAIN_MISSING"]
    if exit.pending_command_id is None:
        return ["RECOVERED_EXIT_PENDING_COMMAND_MISSING"]
    if len(transition.commands) != 1:
        return ["RECOVERED_EXIT_COMMAND_CHAIN_MISSING"]
    command = transition.commands[0]
    codes: list[str] = []
    actions = tuple(dispatch.action for dispatch in dispatches)
    if len({dispatch.dispatch_id for dispatch in dispatches}) != len(dispatches):
        codes.append("RECOVERED_EXIT_DISPATCH_ID_DUPLICATE")
    if len({action.action_id for action in actions}) != len(actions):
        codes.append("RECOVERED_EXIT_ACTION_ID_DUPLICATE")
    if any(action.command_id != command.command_id for action in actions):
        codes.append("RECOVERED_EXIT_COMMAND_ID_MISMATCH")

    actionable_seen = False
    new_dispatch_seen = False
    lookup_count = 0
    for dispatch in dispatches:
        terminal = not dispatch.should_dispatch and not dispatch.requires_lookup
        if terminal and actionable_seen:
            codes.append("RECOVERED_EXIT_DISPATCH_SEQUENCE_INVALID")
        elif dispatch.requires_lookup:
            actionable_seen = True
            lookup_count += 1
            if new_dispatch_seen or lookup_count > 1:
                codes.append("RECOVERED_EXIT_DISPATCH_SEQUENCE_INVALID")
        elif dispatch.should_dispatch:
            actionable_seen = True
            new_dispatch_seen = True

    submit_indexes = [
        index
        for index, action in enumerate(actions)
        if action.kind is not ExitBrokerActionKind.CANCEL_ORDER
    ]
    if submit_indexes and submit_indexes != list(range(submit_indexes[0], len(actions))):
        codes.append("RECOVERED_EXIT_ACTION_ORDER_INVALID")
    for action in actions:
        if action.kind is ExitBrokerActionKind.CANCEL_ORDER:
            identity = action.cancel_identity
            if (
                identity is None
                or identity.symbol != exit.symbol
                or identity.quantity <= 0
                or not 0 <= identity.filled_quantity <= identity.quantity
            ):
                codes.append("RECOVERED_CANCEL_IDENTITY_INVALID")
            elif action.action_id != client_order_id_for(
                f"{command.idempotency_key}:cancel:{identity.client_order_id}"
            ):
                codes.append("RECOVERED_CANCEL_ACTION_ID_INVALID")
            elif command.kind is not PaperExitCommandKind.CANCEL_ENTRY_REMAINDER and (
                identity.side is not PaperOrderSide.SELL
                or identity.order_type != PaperOrderType.STOP.value
                or identity.time_in_force != PaperTimeInForce.GTC.value
                or identity.filled_quantity != 0
                or identity.stop_price is None
            ):
                codes.append("RECOVERED_PROTECTIVE_CANCEL_INVALID")
            continue
        request = action.request
        if (
            request is None
            or action.action_id != client_order_id_for(request.idempotency_key)
            or request.symbol != exit.symbol
            or request.side is not PaperOrderSide.SELL
            or isinstance(request.quantity, bool)
            or not isinstance(request.quantity, int)
            or request.quantity <= 0
        ):
            codes.append("RECOVERED_SUBMISSION_IDENTITY_INVALID")
            continue
        if action.kind is ExitBrokerActionKind.REPLACE_STOP_SELL:
            identity = action.cancel_identity
            if (
                identity is None
                or identity.symbol != exit.symbol
                or identity.side is not PaperOrderSide.SELL
                or identity.order_type != PaperOrderType.STOP.value
                or identity.time_in_force != PaperTimeInForce.GTC.value
                or identity.filled_quantity != 0
                or identity.stop_price is None
                or identity.quantity != request.quantity
                or len(actions) != 1
                or command.kind is not PaperExitCommandKind.RAISE_RUNNER_STOP
                or request.order_type is not PaperOrderType.STOP
                or request.time_in_force is not PaperTimeInForce.GTC
                or request.stop_price is None
            ):
                codes.append("RECOVERED_REPLACE_ACTION_INVALID")
        if action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL and (
            request.order_type is not PaperOrderType.STOP
            or request.time_in_force is not PaperTimeInForce.GTC
            or request.stop_price is None
        ):
            codes.append("RECOVERED_STOP_ACTION_INVALID")
        if action.kind is ExitBrokerActionKind.SUBMIT_MARKET_SELL and (
            request.order_type is not PaperOrderType.MARKET
            or request.time_in_force is not PaperTimeInForce.DAY
            or request.limit_price is not None
            or request.stop_price is not None
        ):
            codes.append("RECOVERED_MARKET_ACTION_INVALID")

    # A replace releases its replaced order exactly like a cancel would.
    cancel_actions = tuple(
        action
        for action in actions
        if action.kind
        in {ExitBrokerActionKind.CANCEL_ORDER, ExitBrokerActionKind.REPLACE_STOP_SELL}
    )
    residual_stops = tuple(
        action for action in actions[:-1] if action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL
    )
    released_quantity = sum(
        action.cancel_identity.quantity - action.cancel_identity.filled_quantity
        for action in cancel_actions
        if action.cancel_identity is not None
    )
    restored_quantity = sum(
        action.request.quantity for action in residual_stops if action.request is not None
    )
    if command.kind is not PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
        if released_quantity - restored_quantity != (command.required_protective_release_quantity):
            codes.append("RECOVERED_EXIT_RELEASE_QUANTITY_MISMATCH")
        if len(residual_stops) > 1:
            codes.append("RECOVERED_EXIT_RESIDUAL_PROTECTION_INVALID")

    final = actions[-1]
    if exit.phase is PaperExitPhase.ENTRY_CANCEL_PENDING:
        identity = final.cancel_identity
        if (
            len(actions) != 1
            or final.kind is not ExitBrokerActionKind.CANCEL_ORDER
            or identity is None
            or identity.client_order_id != exit.entry_client_order_id
            or identity.side is not PaperOrderSide.BUY
            or identity.order_type != PaperOrderType.LIMIT.value
            or identity.time_in_force != PaperTimeInForce.DAY.value
            or identity.quantity - identity.filled_quantity != command.quantity
        ):
            codes.append("RECOVERED_ENTRY_CANCEL_CHAIN_INVALID")
    elif exit.phase in {
        PaperExitPhase.RUNNER_STOP_PENDING,
        PaperExitPhase.PROTECTION_RESTORE_PENDING,
    }:
        request = final.request
        replace_final = (
            final.kind is ExitBrokerActionKind.REPLACE_STOP_SELL
            and exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
        )
        if (
            (final.kind is not ExitBrokerActionKind.SUBMIT_STOP_SELL and not replace_final)
            or final.action_id != exit.pending_command_id
            or request is None
            or request.idempotency_key != command.idempotency_key
            or request.quantity != command.quantity
            or request.stop_price != command.stop_price
            or residual_stops
        ):
            codes.append("RECOVERED_RUNNER_STOP_CHAIN_INVALID")
    elif exit.phase in {
        PaperExitPhase.FIRST_REDUCTION_PENDING,
        PaperExitPhase.FULL_EXIT_PENDING,
    }:
        request = final.request
        if (
            final.kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL
            or final.action_id != exit.pending_command_id
            or request is None
            or request.idempotency_key != command.idempotency_key
            or request.quantity != command.quantity
            or request.stop_price is not None
        ):
            codes.append("RECOVERED_MARKET_EXIT_CHAIN_INVALID")
    else:
        codes.append("RECOVERED_EXIT_PHASE_NOT_PENDING")
    return list(dict.fromkeys(codes))


def _command_codes(
    plan: PaperTradePlan,
    exit: PaperExit,
    command: PaperExitCommand,
    snapshot: PaperExitBrokerSnapshot,
    *,
    validate_current_capacity: bool,
) -> list[str]:
    codes: list[str] = []
    if not isinstance(command.kind, PaperExitCommandKind):
        return ["EXIT_COMMAND_KIND_INVALID"]
    price = "none" if command.stop_price is None else format(command.stop_price, "f")
    expected_key = ":".join(
        (
            "paper-exit",
            exit.plan_decision_hash,
            command.kind.value,
            str(command.quantity),
            str(command.required_protective_release_quantity),
            price,
        )
    )
    if command.kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION:
        if command.compensation is None:
            return ["EXIT_COMPENSATION_UNAVAILABLE"]
        expected_key = (
            f"paper-exit:{plan.decision_hash}:RESTORE_PRIOR_PROTECTION:"
            + sha256(command.compensation.original_command_id.encode()).hexdigest()[:24]
        )
    else:
        expected_key += refused_replace_key_suffix(exit, command.kind)
        if any(r[0] == command.kind.value for r in exit.restored_actions):
            expected_key += ":retry1"
    if command.idempotency_key != expected_key or command.command_id != client_order_id_for(
        expected_key
    ):
        codes.append("EXIT_COMMAND_IDENTITY_MISMATCH")
    if command.symbol != plan.symbol:
        codes.append("EXIT_COMMAND_SYMBOL_MISMATCH")
    if (
        isinstance(command.quantity, bool)
        or not isinstance(command.quantity, int)
        or command.quantity <= 0
    ):
        codes.append("EXIT_COMMAND_QUANTITY_INVALID")
    expected_phase = {
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER: PaperExitPhase.ENTRY_CANCEL_PENDING,
        PaperExitCommandKind.FIRST_REDUCTION: PaperExitPhase.FIRST_REDUCTION_PENDING,
        PaperExitCommandKind.RAISE_RUNNER_STOP: PaperExitPhase.RUNNER_STOP_PENDING,
        PaperExitCommandKind.EMERGENCY_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.EVENT_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.TIME_EXIT: PaperExitPhase.FULL_EXIT_PENDING,
        PaperExitCommandKind.RESTORE_PRIOR_PROTECTION: PaperExitPhase.PROTECTION_RESTORE_PENDING,
    }[command.kind]
    if exit.phase is not expected_phase or exit.pending_command_id != command.command_id:
        codes.append("EXIT_COMMAND_PHASE_MISMATCH")
    if command.kind is PaperExitCommandKind.FIRST_REDUCTION and (
        exit.first_reduction_quantity != command.quantity
    ):
        codes.append("FIRST_REDUCTION_COMMAND_MISMATCH")
    if command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP and (
        exit.pending_runner_stop != command.stop_price
    ):
        codes.append("RUNNER_STOP_COMMAND_MISMATCH")
    if command.kind in {
        PaperExitCommandKind.EMERGENCY_EXIT,
        PaperExitCommandKind.EVENT_EXIT,
        PaperExitCommandKind.TIME_EXIT,
    } and (
        exit.pending_full_exit_kind is not command.kind
        or exit.pending_full_exit_quantity != command.quantity
    ):
        codes.append("FULL_EXIT_COMMAND_MISMATCH")
    if command.kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
        if (
            command.reduce_only is not False
            or command.stop_price is not None
            or (
                validate_current_capacity
                and command.maximum_aggregate_sell_quantity != snapshot.position_quantity
            )
        ):
            codes.append("ENTRY_CANCEL_COMMAND_INVALID")
    elif command.reduce_only is not True or (
        validate_current_capacity
        and (
            command.quantity > snapshot.position_quantity
            or command.maximum_aggregate_sell_quantity != snapshot.position_quantity
        )
    ):
        codes.append("EXIT_REDUCE_ONLY_BOUNDARY_INVALID")
    if command.kind in {
        PaperExitCommandKind.RAISE_RUNNER_STOP,
        PaperExitCommandKind.RESTORE_PRIOR_PROTECTION,
    }:
        if (
            not isinstance(command.stop_price, Decimal)
            or not command.stop_price.is_finite()
            or command.stop_price <= 0
        ):
            codes.append("RUNNER_STOP_PRICE_INVALID")
    elif command.stop_price is not None:
        codes.append("UNEXPECTED_EXIT_STOP_PRICE")
    return codes


def _actions_for(
    plan: PaperTradePlan,
    exit: PaperExit,
    command: PaperExitCommand,
    snapshot: PaperExitBrokerSnapshot,
    *,
    replace_stop: bool = False,
) -> tuple[tuple[ExitBrokerAction, ...], list[str]]:
    if command.kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER:
        return _entry_cancel_actions(plan, exit, command, snapshot)
    return _sell_actions(command, snapshot, replace_stop=replace_stop)


def _emergency_exit_transition(
    current: PaperExit,
    snapshot: PaperExitBrokerSnapshot,
) -> PaperExitTransition | None:
    """Create one deterministic full-exit fallback from fresh broker capacity."""
    quantity = snapshot.position_quantity
    release = snapshot.aggregate_open_sell_quantity
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
        or isinstance(release, bool)
        or not isinstance(release, int)
        or release < 0
        or snapshot.available_long_quantity + release < quantity
    ):
        return None
    key = ":".join(
        (
            "paper-exit",
            current.plan_decision_hash,
            PaperExitCommandKind.EMERGENCY_EXIT.value,
            str(quantity),
            str(release),
            "none",
        )
    )
    command = PaperExitCommand(
        command_id=client_order_id_for(key),
        idempotency_key=key,
        kind=PaperExitCommandKind.EMERGENCY_EXIT,
        symbol=current.symbol,
        quantity=quantity,
        reduce_only=True,
        stop_price=None,
        required_protective_release_quantity=release,
        maximum_aggregate_sell_quantity=quantity,
    )
    return PaperExitTransition(
        replace(
            current,
            phase=PaperExitPhase.FULL_EXIT_PENDING,
            pending_runner_stop=None,
            pending_command_id=command.command_id,
            pending_full_exit_kind=PaperExitCommandKind.EMERGENCY_EXIT,
            pending_full_exit_quantity=quantity,
            last_broker_position_quantity=quantity,
            last_observed_at=snapshot.observed_at,
        ),
        (command,),
    )


def _snapshot_after_confirmed_cancel(
    snapshot: PaperExitBrokerSnapshot,
    identity: ExitOrderIdentity,
) -> PaperExitBrokerSnapshot | None:
    """Project one broker-confirmed cancel onto the same fresh snapshot."""
    matching = tuple(
        order
        for order in snapshot.protective_orders
        if order.broker_order_id == identity.broker_order_id
        and order.client_order_id == identity.client_order_id
    )
    if len(matching) != 1 or not _order_matches_identity(matching[0], identity):
        return None
    released = identity.quantity - identity.filled_quantity
    if released < 0 or released > snapshot.aggregate_open_sell_quantity:
        return None
    return replace(
        snapshot,
        available_long_quantity=snapshot.available_long_quantity + released,
        aggregate_open_sell_quantity=snapshot.aggregate_open_sell_quantity - released,
        protective_orders=tuple(
            order
            for order in snapshot.protective_orders
            if order.broker_order_id != identity.broker_order_id
        ),
    )


def _entry_cancel_actions(
    plan: PaperTradePlan,
    exit: PaperExit,
    command: PaperExitCommand,
    snapshot: PaperExitBrokerSnapshot,
) -> tuple[tuple[ExitBrokerAction, ...], list[str]]:
    order = snapshot.entry_order
    if order is None:
        return (), ["ENTRY_ORDER_FACT_MISSING"]
    quantity = _whole(order.quantity)
    filled = _whole(order.filled_quantity, allow_zero=True)
    if (
        quantity != plan.quantity
        or filled is None
        or quantity is None
        or command.quantity != quantity - filled
        or filled != snapshot.position_quantity
        or order.client_order_id != exit.entry_client_order_id
        or order.symbol != plan.symbol
        or order.side is not PaperOrderSide.BUY
        or order.order_type != PaperOrderType.LIMIT.value
        or order.time_in_force != PaperTimeInForce.DAY.value
        or order.limit_price != plan.maximum_entry
        or _status(order.status)
        not in {AlpacaOrderStatusClass.WORKING, AlpacaOrderStatusClass.PARTIALLY_FILLED}
    ):
        return (), ["ENTRY_CANCEL_ORDER_MISMATCH"]
    identity = _identity(order, quantity, filled)
    key = f"{command.idempotency_key}:cancel:{order.client_order_id}"
    return (
        (
            ExitBrokerAction(
                client_order_id_for(key),
                ExitBrokerActionKind.CANCEL_ORDER,
                command.command_id,
                cancel_identity=identity,
            ),
        ),
        [],
    )


def _sell_actions(
    command: PaperExitCommand,
    snapshot: PaperExitBrokerSnapshot,
    *,
    replace_stop: bool = False,
) -> tuple[tuple[ExitBrokerAction, ...], list[str]]:
    rows: list[tuple[AlpacaPaperOrder, int]] = []
    for order in snapshot.protective_orders:
        quantity = _whole(order.quantity)
        filled = _whole(order.filled_quantity, allow_zero=True)
        if (
            quantity is None
            or filled is None
            or filled != 0
            or order.symbol != snapshot.symbol
            or order.side is not PaperOrderSide.SELL
            or order.order_type != PaperOrderType.STOP.value
            or order.time_in_force != PaperTimeInForce.GTC.value
            or order.stop_price is None
            or not isinstance(order.stop_price, Decimal)
            or not order.stop_price.is_finite()
            or order.stop_price <= 0
            or _status(order.status) is not AlpacaOrderStatusClass.WORKING
        ):
            return (), ["PROTECTIVE_ORDER_FACT_INVALID"]
        rows.append((order, quantity))
    if len({order.broker_order_id for order, _ in rows}) != len(rows) or len(
        {order.client_order_id for order, _ in rows}
    ) != len(rows):
        return (), ["PROTECTIVE_ORDER_ID_DUPLICATE"]
    total = sum(quantity for _, quantity in rows)
    if total != snapshot.aggregate_open_sell_quantity:
        return (), ["OPEN_SELL_FACTS_INCOMPLETE"]
    release = command.required_protective_release_quantity
    if isinstance(release, bool) or not isinstance(release, int) or release < 0 or release > total:
        return (), ["PROTECTIVE_RELEASE_INVALID"]
    if command.quantity > snapshot.available_long_quantity + release:
        return (), ["EXIT_SELL_EXCEEDS_RELEASED_CAPACITY"]
    if command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP:
        if release == 0 or release != total or command.quantity != snapshot.position_quantity:
            return (), ["RUNNER_STOP_REPLACEMENT_INVALID"]
        replacement = _runner_stop_replace_action(command, rows) if replace_stop else None
        if replacement is not None:
            return (replacement,), []
        selected = sorted(rows, key=lambda item: item[0].broker_order_id)
    else:
        selected = []
        released = 0
        if release:
            for row in sorted(rows, key=lambda item: (item[1], item[0].broker_order_id)):
                selected.append(row)
                released += row[1]
                if released >= release:
                    break
        if released < release:
            return (), ["PROTECTIVE_RELEASE_INVALID"]

    actions: list[ExitBrokerAction] = []
    for order, quantity in selected:
        key = f"{command.idempotency_key}:cancel:{order.client_order_id}"
        actions.append(
            ExitBrokerAction(
                client_order_id_for(key),
                ExitBrokerActionKind.CANCEL_ORDER,
                command.command_id,
                cancel_identity=_identity(order, quantity, 0),
            )
        )
    released_total = sum(quantity for _, quantity in selected)
    residual = released_total - release
    if residual:
        source = selected[-1][0]
        assert source.stop_price is not None
        key = ":".join(
            (
                command.idempotency_key,
                "restore-protection",
                source.client_order_id,
                str(residual),
                format(source.stop_price, "f"),
            )
        )
        request = PaperOrderRequest(
            symbol=command.symbol,
            quantity=residual,
            side=PaperOrderSide.SELL,
            order_type=PaperOrderType.STOP,
            time_in_force=PaperTimeInForce.GTC,
            idempotency_key=key,
            stop_price=source.stop_price,
        )
        actions.append(
            ExitBrokerAction(
                client_order_id_for(key),
                ExitBrokerActionKind.SUBMIT_STOP_SELL,
                command.command_id,
                request=request,
            )
        )
    if command.kind in {
        PaperExitCommandKind.RAISE_RUNNER_STOP,
        PaperExitCommandKind.RESTORE_PRIOR_PROTECTION,
    }:
        if command.stop_price is None:
            return (), ["RUNNER_STOP_PRICE_MISSING"]
        request = PaperOrderRequest(
            symbol=command.symbol,
            quantity=command.quantity,
            side=PaperOrderSide.SELL,
            order_type=PaperOrderType.STOP,
            time_in_force=PaperTimeInForce.GTC,
            idempotency_key=command.idempotency_key,
            stop_price=command.stop_price,
        )
        kind = ExitBrokerActionKind.SUBMIT_STOP_SELL
    else:
        if command.stop_price is not None:
            return (), ["MARKET_EXIT_HAS_STOP_PRICE"]
        request = PaperOrderRequest(
            symbol=command.symbol,
            quantity=command.quantity,
            side=PaperOrderSide.SELL,
            order_type=PaperOrderType.MARKET,
            time_in_force=PaperTimeInForce.DAY,
            idempotency_key=command.idempotency_key,
        )
        kind = ExitBrokerActionKind.SUBMIT_MARKET_SELL
    actions.append(
        ExitBrokerAction(
            command.command_id,
            kind,
            command.command_id,
            request=request,
        )
    )
    aggregate_after = total - release + command.quantity
    if aggregate_after > command.maximum_aggregate_sell_quantity:
        return (), ["EXIT_AGGREGATE_SELL_LIMIT_EXCEEDED"]
    return tuple(actions), []


def _runner_stop_replace_action(
    command: PaperExitCommand,
    rows: list[tuple[AlpacaPaperOrder, int]],
) -> ExitBrokerAction | None:
    """The gap-free runner raise: replace the one working stop in place.

    Only one leg covering the whole position, in status ``new`` (Alpaca does
    not replace ``accepted``/``pending_*`` orders), at a different price.
    Several legs cannot be merged by one replace, so they keep
    cancel-then-submit, as does every other command.
    """
    if len(rows) != 1 or command.stop_price is None:
        return None
    order, quantity = rows[0]
    if (
        order.status.strip().lower() != "new"
        or quantity != command.quantity
        or order.stop_price == command.stop_price
    ):
        return None
    request = PaperOrderRequest(
        symbol=command.symbol,
        quantity=command.quantity,
        side=PaperOrderSide.SELL,
        order_type=PaperOrderType.STOP,
        time_in_force=PaperTimeInForce.GTC,
        idempotency_key=command.idempotency_key,
        stop_price=command.stop_price,
    )
    return ExitBrokerAction(
        command.command_id,
        ExitBrokerActionKind.REPLACE_STOP_SELL,
        command.command_id,
        cancel_identity=_identity(order, quantity, 0),
        request=request,
    )


def _replace_retry_waits(command: PaperExitCommand, snapshot: PaperExitBrokerSnapshot) -> bool:
    """A retried raise over one full stop that is not (yet) replaceable."""
    stops = snapshot.protective_orders
    return bool(
        command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
        and len(stops) == 1
        and _whole(stops[0].quantity) == command.quantity
        and stops[0].status.strip().lower() != "new"
    )


def _replace_fact_code(action: ExitBrokerAction, snapshot: PaperExitBrokerSnapshot) -> str:
    """Fresh-fact gate before a replace: its target still works, capacity holds."""
    identity, request = action.cancel_identity, action.request
    assert identity is not None and request is not None
    working = tuple(
        order
        for order in snapshot.protective_orders
        if order.broker_order_id == identity.broker_order_id
    )
    if len(working) != 1 or not _order_matches_identity(working[0], identity):
        return "EXIT_CANCEL_IDENTITY_MISMATCH"
    released = identity.quantity - identity.filled_quantity
    if (
        request.quantity > snapshot.available_long_quantity + released
        or snapshot.aggregate_open_sell_quantity - released + request.quantity
        > snapshot.position_quantity
    ):
        return "EXIT_FRESH_CAPACITY_UNAVAILABLE"
    return ""


def _replaced_order_identity_matches(order: AlpacaPaperOrder, expected: ExitOrderIdentity) -> bool:
    """The replaced order is the same order; only its status and fills may move."""
    return (
        order.broker_order_id == expected.broker_order_id
        and order.client_order_id == expected.client_order_id
        and order.symbol == expected.symbol
        and _whole(order.quantity) == expected.quantity
        and order.side is expected.side
        and order.order_type == expected.order_type
        and order.time_in_force == expected.time_in_force
        and order.stop_price == expected.stop_price
    )


def _prior_stop_confirmed_absent(
    prior: PriorProtection,
    snapshot: PaperExitBrokerSnapshot,
    dispatches: tuple[JournaledExitDispatch, ...] = (),
) -> bool:
    matches = _confirmed_prior_orders(prior, snapshot)
    if (
        not snapshot.complete
        or matches is None
        or not 0 < snapshot.position_quantity <= prior.total_quantity
        or snapshot.available_long_quantity <= 0
        or snapshot.available_long_quantity + snapshot.aggregate_open_sell_quantity
        != snapshot.position_quantity
    ):
        return False
    assert matches is not None
    market_filled = Decimal(0)
    for item in dispatches:
        if item.action.kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL:
            continue
        found = [
            o
            for o in snapshot.recent_orders
            if item.action.request is not None
            and o.client_order_id == client_order_id_for(item.action.request.idempotency_key)
        ]
        if len(found) > 1:
            return False
        if found:
            observed = found[0]
            if (
                not _submission_identity_matches(item.action, observed)
                or observed.status not in {"filled", "canceled", "expired", "rejected"}
                or not 0 <= observed.filled_quantity <= observed.quantity
            ):
                return False
            market_filled += observed.filled_quantity
    if (
        any(
            stop.stop_price != prior.stop_price
            or stop.filled_quantity != 0
            or (
                stop not in matches
                and not any(
                    item.action.kind is ExitBrokerActionKind.SUBMIT_STOP_SELL
                    and _submitted_order_matches(item.action, stop)
                    for item in dispatches
                )
            )
            for stop in snapshot.protective_orders
        )
        or sum((stop.quantity for stop in snapshot.protective_orders), Decimal(0))
        != snapshot.aggregate_open_sell_quantity
    ):
        return False
    return snapshot.position_quantity == (
        prior.total_quantity - sum((o.filled_quantity for o in matches), Decimal(0)) - market_filled
    )


def _acknowledged_market_sell_ended(
    dispatch: JournaledExitDispatch,
    snapshot: PaperExitBrokerSnapshot,
) -> bool:
    """PS-104: a settled market-sell dispatch whose broker order ended unfilled.

    The dispatch needs no send, lookup or compensation, and exactly one broker
    order with its deterministic identity is rejected, canceled or expired with
    part of its quantity unfilled.
    """
    action = dispatch.action
    request = action.request
    if (
        action.kind is not ExitBrokerActionKind.SUBMIT_MARKET_SELL
        or request is None
        or dispatch.should_dispatch
        or dispatch.requires_lookup
        or dispatch.compensation_required
    ):
        return False
    found = [
        order
        for order in snapshot.recent_orders
        if order.client_order_id == client_order_id_for(request.idempotency_key)
    ]
    return bool(
        len(found) == 1
        and _submission_identity_matches(action, found[0])
        and found[0].status in {"canceled", "expired", "rejected"}
        and 0 <= found[0].filled_quantity < found[0].quantity
        and found[0] not in snapshot.protective_orders
    )


def _confirmed_prior_orders(
    prior: PriorProtection,
    snapshot: PaperExitBrokerSnapshot,
) -> tuple[AlpacaPaperOrder, ...] | None:
    """Confirm every original leg; a working leg stays protected, never assumed canceled."""
    result = []
    for client_id, broker_id, quantity in prior.stop_identities:
        found = [o for o in snapshot.recent_orders if o.broker_order_id == broker_id]
        if len(found) != 1:
            return None
        order = found[0]
        if (
            order.client_order_id != client_id
            or order.quantity != quantity
            or order.symbol != snapshot.symbol
            or order.side is not PaperOrderSide.SELL
            or order.order_type != "stop"
            or order.time_in_force != "gtc"
            or order.stop_price != prior.stop_price
            or not 0 <= order.filled_quantity < order.quantity
            or (
                order.status != "canceled"
                and not (
                    _status(order.status) is AlpacaOrderStatusClass.WORKING
                    and order.filled_quantity == 0
                    and order in snapshot.protective_orders
                )
            )
        ):
            return None
        result.append(order)
    if not any(order.status == "canceled" for order in result):
        return None
    return tuple(result)


def _identity(order: AlpacaPaperOrder, quantity: int, filled_quantity: int) -> ExitOrderIdentity:
    return ExitOrderIdentity(
        order.broker_order_id,
        order.client_order_id,
        order.symbol,
        quantity,
        filled_quantity,
        order.side,
        order.order_type,
        order.time_in_force,
        order.stop_price,
    )


def _order_matches_identity(order: AlpacaPaperOrder, expected: ExitOrderIdentity) -> bool:
    return (
        order.broker_order_id == expected.broker_order_id
        and order.client_order_id == expected.client_order_id
        and order.symbol == expected.symbol
        and _whole(order.quantity) == expected.quantity
        and _whole(order.filled_quantity, allow_zero=True) == expected.filled_quantity
        and order.side is expected.side
        and order.order_type == expected.order_type
        and order.time_in_force == expected.time_in_force
        and order.stop_price == expected.stop_price
    )


def _submitted_order_matches(action: ExitBrokerAction, order: AlpacaPaperOrder) -> bool:
    request = action.request
    assert request is not None
    status = _status(order.status)
    if status not in {
        AlpacaOrderStatusClass.WORKING,
        AlpacaOrderStatusClass.PARTIALLY_FILLED,
        AlpacaOrderStatusClass.FILLED,
    }:
        return False
    filled = _whole(order.filled_quantity, allow_zero=True)
    if filled is None or filled > request.quantity:
        return False
    if request.order_type is PaperOrderType.STOP and filled != 0:
        return False
    return _submission_identity_matches(action, order)


def _submission_identity_matches(
    action: ExitBrokerAction,
    order: AlpacaPaperOrder,
) -> bool:
    request = action.request
    assert request is not None
    return (
        order.client_order_id == client_order_id_for(request.idempotency_key)
        and order.symbol == request.symbol
        and _whole(order.quantity) == request.quantity
        and order.side is request.side
        and order.order_type == request.order_type.value
        and order.time_in_force == request.time_in_force.value
        and order.limit_price == request.limit_price
        and order.stop_price == request.stop_price
    )


def _whole(value: Decimal, *, allow_zero: bool = False) -> int | None:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or value != value.to_integral_value()
    ):
        return None
    result = int(value)
    if result < 0 or (result == 0 and not allow_zero):
        return None
    return result


def _status(value: str) -> AlpacaOrderStatusClass | None:
    try:
        return classify_order_status(value)
    except ValueError:
        return None


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware.")
