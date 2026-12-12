"""Fail-closed supervisor for plan-only and autonomous Paper cycles.

The default entry point composes the concrete PostgreSQL Paper runtime only when
every explicit configuration and ``PaperRuntimeSafety`` gate is satisfied. With
the default-disabled gates it performs no provider access or broker mutation.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant import stale_data
from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperAccount,
    PaperOrderSide,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import (
    ActivationObservation,
    ApprovalStatus,
    CommandKind,
    EntryFillFact,
    EntryIntentStatus,
    ExecutionApproval,
    ExitObservation,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    PaperExit,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    apply_exit_observation,
    new_paper_exit,
    observed_pristine_entry_placeholder,
)
from swing_trading_assistant.execution.paper_exit import (
    _entry_metrics,
    _observation_codes,
    _time_exit_due,
    first_reduction_protection_restore_required,
    first_reduction_sell_covers_unprotected,
    full_exit_protection_restore_required,
    full_exit_sell_covers_position,
    initial_protection_pending,
    initial_protection_quarantine,
    last_full_trade_observation,
)
from swing_trading_assistant.exit_capabilities import (
    BrokerProtectionFacts,
    ExitCapabilityAssessment,
    ProtectionObservation,
    ProtectionReportingContext,
    broker_protection_observation,
    protection_observation,
)
from swing_trading_assistant.paper_account_policy import (
    paper_account_policy_reason_codes,
)
from swing_trading_assistant.plan_only_state import PLANNER_DEGRADED_REASON_CODES
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.strategy.exit_policy import (
    TRAILING_V2_MAX_SESSIONS,
    TRAILING_V2_POLICY,
)
from swing_trading_assistant.workflows.paper_execution import (
    JournaledDispatch,
    PaperExecutionWorkflowResult,
    RejectedProtectiveStopResolution,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    CLOSED_SESSION_PROTECTION_RESTORED,
    EXIT_IN_PROGRESS,
    ExitApplicationStatus,
    JournaledExitDispatch,
    PaperExitApplicationGates,
    PaperExitApplicationResult,
    PaperExitBrokerSnapshot,
    _initial_protection_recovery_codes,
)

DEFAULT_POLL_SECONDS = 30.0
MAX_PREFLIGHT_AGE = timedelta(seconds=60)
MAX_EXIT_FACT_AGE = timedelta(seconds=5)
# Entry preflight could not verify broker truth in a cycle whose exit chain had
# just made broker calls: a benign, fail-closed skip (BLOCKED), retried next cycle.
ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS = "ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS"
# W-42 (D): while closed, the journaled restore stop works and covers exactly the
# position. A degraded warning, never a quarantine page.
CLOSED_SESSION_RESTORED_STOP_WORKING = "CLOSED_SESSION_RESTORED_STOP_WORKING"
# Owner Q3: a protected partial mandatory exit stays visible as a warning.
MANDATORY_PARTIAL_REVIEW_REQUIRED = "MANDATORY_PARTIAL_REVIEW_REQUIRED"
CLOSED_SESSION_WARNING_CODES = frozenset(
    {CLOSED_SESSION_RESTORED_STOP_WORKING, MANDATORY_PARTIAL_REVIEW_REQUIRED}
)
# Owner Q2: only these end an exit sell for a closed-session restore.
# done_for_day (and anything still working) is not terminal.
_CLOSED_RESTORE_SELL_STATUSES = frozenset({"canceled", "expired", "rejected"})
_EXIT_SELL_PHASES = frozenset(
    {PaperExitPhase.FULL_EXIT_PENDING, PaperExitPhase.FIRST_REDUCTION_PENDING}
)
# PS-106: one plan's entry recovery raised (its transaction rolled back); the
# cycle still completes for the other plans and reports BLOCKED with this code.
ENTRY_RECOVERY_JOURNAL_REFUSED = "ENTRY_RECOVERY_JOURNAL_REFUSED"


class WorkerMode(StrEnum):
    DISABLED = "DISABLED"
    PLAN_ONLY = "PLAN_ONLY"
    PAPER = "PAPER"


class WorkerCycleStatus(StrEnum):
    IDLE = "IDLE"
    PLAN_ONLY_COMPLETE = "PLAN_ONLY_COMPLETE"
    RECOVERY_COMPLETE = "RECOVERY_COMPLETE"
    PAPER_CYCLE_COMPLETE = "PAPER_CYCLE_COMPLETE"
    BLOCKED = "BLOCKED"
    FAILED_CLOSED = "FAILED_CLOSED"


@dataclass(frozen=True, slots=True)
class PlanOnlyCycleResult:
    evaluated: int = 0
    published: int = 0
    submission_attempted: bool = False
    already_processed: bool = False
    retry_deferred: bool = False
    unresolved_failure: bool = False
    nomination_coverage_complete: bool = True
    discovery_source_count: int = 0
    discovery_nominated: int = 0
    discovery_assessed: int = 0
    discovery_pending: int = 0
    # Completed Champion output with a degraded post-publication part
    # (plan_only_state.PLANNER_DEGRADED_REASON_CODES), in canonical order.
    degraded_reason_codes: tuple[str, ...] = ()
    # The Paper strategy authority is frozen: no new plans, upkeep only.
    strategy_frozen: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.degraded_reason_codes, tuple)
            or any(code not in PLANNER_DEGRADED_REASON_CODES
                   for code in self.degraded_reason_codes)
            or len(set(self.degraded_reason_codes)) != len(self.degraded_reason_codes)
            or (self.unresolved_failure and self.degraded_reason_codes)
        ):
            raise ValueError("Plan-only degraded reason codes are invalid.")
        if (
            type(self.unresolved_failure) is not bool
            or type(self.nomination_coverage_complete) is not bool
            or type(self.strategy_frozen) is not bool
        ):
            raise ValueError("Plan-only task health flags must be boolean.")
        if self.unresolved_failure and (
            self.already_processed or not self.nomination_coverage_complete
        ):
            raise ValueError("Unresolved failure cannot report usable completion.")
        if self.evaluated < 0 or self.published < 0 or self.published > self.evaluated:
            raise ValueError("Plan-only cycle counts are invalid.")
        if (
            self.discovery_source_count < 0
            or self.discovery_nominated < 0
            or self.discovery_assessed < 0
            or self.discovery_pending < 0
            or self.discovery_nominated > self.discovery_source_count
        ):
            raise ValueError("Plan-only discovery counts are invalid.")
        if self.already_processed + self.retry_deferred + self.strategy_frozen > 1:
            raise ValueError("Plan-only cycle cannot have two idle outcomes.")
        if self.strategy_frozen and (
            self.degraded_reason_codes or not self.nomination_coverage_complete
        ):
            raise ValueError("A frozen plan-only cycle reports no planner output.")
        if (self.already_processed or self.retry_deferred or self.strategy_frozen) and (
            self.evaluated
            or self.published
            or self.submission_attempted
            or self.discovery_source_count
            or self.discovery_nominated
            or self.discovery_assessed
            or self.discovery_pending
        ):
            raise ValueError("An idle plan-only cycle cannot report work or submission.")


class EntryClaimGateBlocked(RuntimeError):
    """The atomic ENTRY claim rejected the plan under the portfolio policy.

    Nothing was claimed or submitted (the claim transaction rolled back). This
    is an entry gate block for this cycle, not a worker failure; any other
    claim conflict (identity, checkpoint, concurrency) still fails closed.
    """

    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        if not reason_codes:
            raise ValueError("An entry claim gate block requires reason codes.")
        super().__init__("Triggered ENTRY was gate-blocked by the portfolio policy.")
        self.reason_codes = reason_codes


@dataclass(frozen=True, slots=True)
class PaperCyclePreflight:
    """Sanitized readiness facts collected before recovery, claim, or activation."""

    account: AlpacaPaperAccount | None = None
    candidate_plan: PaperTradePlan | None = None
    account_complete: bool = False
    account_eligible: bool = False
    market_session_open: bool = False
    market_session_close_at: datetime | None = None
    reconciliation_complete: bool = False
    reconciliation_clear: bool = False
    bootstrap_clear: bool = False
    # PS-100 (reporting only): this cycle recorded a broker checkpoint and it is
    # not CLEAR for a broker/journal reason (account-policy/cash codes alone do
    # not count). Never set on the throttled path, which reads no broker facts.
    checkpoint_mismatch: bool = False
    broker_observed_at: datetime | None = None
    checkpoint_id: UUID | None = None
    checkpoint_hash: str | None = None
    known_terminal_recent_orders_snapshot_hash: str | None = None
    recent_order_semantic_snapshot_hash: str | None = None
    known_open_orders_snapshot_hash: str | None = None
    portfolio_commitment_snapshot_hash: str | None = None
    data_eligible: bool = False
    event_eligible: bool = False
    research_eligible: bool = False
    cash_eligible: bool = False
    exposure_eligible: bool = False
    broker_policy_eligible: bool = False
    kill_switch_engaged: bool = True
    reason_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if any(not code or len(code) > 96 or not code.isascii() for code in self.reason_codes):
            raise ValueError("Paper preflight reason codes are invalid.")
        if self.checkpoint_hash is not None and (
            len(self.checkpoint_hash) != 64
            or any(value not in "0123456789abcdef" for value in self.checkpoint_hash)
        ):
            raise ValueError("Paper preflight checkpoint hash is invalid.")
        if self.checkpoint_mismatch and (
            self.checkpoint_id is None
            or (self.reconciliation_clear and self.bootstrap_clear)
        ):
            raise ValueError("A checkpoint mismatch requires a recorded, not-clear checkpoint.")

    @property
    def safe_for_new_entry(self) -> bool:
        return all(
            (
                self.account_complete,
                self.account_eligible,
                not paper_account_policy_reason_codes(self.account),
                self.market_session_open,
                self.reconciliation_complete,
                self.reconciliation_clear,
                self.bootstrap_clear,
                self.data_eligible,
                self.event_eligible,
                self.research_eligible,
                self.cash_eligible,
                self.exposure_eligible,
                self.broker_policy_eligible,
                not self.kill_switch_engaged,
            )
        )


@dataclass(frozen=True, slots=True)
class PaperExecutionWork:
    plan: PaperTradePlan
    execution: PaperExecution
    activation_observation: ActivationObservation | None = None
    recovery_dispatches: tuple[JournaledDispatch, ...] = ()

    def __post_init__(self) -> None:
        expected_client_order_id = client_order_id_for(f"paper-entry:{self.plan.decision_hash}")
        if (
            self.execution.plan_decision_hash != self.plan.decision_hash
            or self.execution.setup_key != self.plan.setup_key
            or self.execution.client_order_id != expected_client_order_id
            or self.execution.requested_quantity != self.plan.quantity
        ):
            raise ValueError("Recovered execution does not match its immutable plan.")
        if (
            self.activation_observation is not None
            and self.activation_observation.symbol != self.plan.symbol
        ):
            raise ValueError("Activation observation does not match its immutable plan.")


@dataclass(frozen=True, slots=True)
class PaperRecoveryBatch:
    work_items: tuple[PaperExecutionWork, ...] = ()
    outstanding_dispatch_count: int = 0
    requires_lookup_count: int = 0
    pending_dispatch_count: int = 0
    blocked_dispatch_count: int = 0

    def __post_init__(self) -> None:
        counts = (
            self.outstanding_dispatch_count,
            self.requires_lookup_count,
            self.pending_dispatch_count,
            self.blocked_dispatch_count,
        )
        if any(value < 0 for value in counts):
            raise ValueError("Recovery dispatch counts cannot be negative.")
        if (
            self.requires_lookup_count + self.pending_dispatch_count + self.blocked_dispatch_count
            != self.outstanding_dispatch_count
        ):
            raise ValueError("Recovery dispatch classification is incomplete.")


@dataclass(frozen=True, slots=True)
class PaperExitRecoveryWork:
    """One hash-verified durable exit event and its complete action chain."""

    plan: PaperTradePlan
    previous_exit: PaperExit
    transition: PaperExitTransition
    dispatches: tuple[JournaledExitDispatch, ...] = ()
    exit_event_version: int = 1

    def __post_init__(self) -> None:
        current = self.transition.exit
        expected_entry_id = client_order_id_for(f"paper-entry:{self.plan.decision_hash}")
        if (
            isinstance(self.exit_event_version, bool)
            or not isinstance(self.exit_event_version, int)
            or self.exit_event_version <= 0
        ):
            raise ValueError("Recovered exit event version must be positive.")
        if any(
            value.setup_key != self.plan.setup_key
            or value.plan_decision_hash != self.plan.decision_hash
            or value.symbol != self.plan.symbol
            or value.entry_client_order_id != expected_entry_id
            for value in (self.previous_exit, current)
        ):
            raise ValueError("Recovered exit does not match its immutable plan.")
        if bool(self.dispatches) != bool(self.transition.commands):
            raise ValueError("Recovered exit command and action chain are incomplete.")
        if len(self.transition.commands) > 1:
            raise ValueError("Recovered exit contains multiple commands.")

    @property
    def exit(self) -> PaperExit:
        return self.transition.exit


@dataclass(frozen=True, slots=True)
class PaperExitRecoveryBatch:
    work_items: tuple[PaperExitRecoveryWork, ...] = ()


@dataclass(frozen=True, slots=True)
class PaperExitCycleFacts:
    """One coherent typed observation and its application broker snapshot."""

    observation: ExitObservation
    broker_snapshot: PaperExitBrokerSnapshot

    def __post_init__(self) -> None:
        observation = self.observation
        snapshot = self.broker_snapshot
        if (
            observation.symbol != snapshot.symbol
            or observation.broker_observed_at != snapshot.observed_at
            or observation.broker_snapshot_complete != snapshot.complete
            or observation.regular_session_open != snapshot.regular_session_open
            or observation.broker_position_quantity != snapshot.position_quantity
            or observation.broker_available_long_quantity != snapshot.available_long_quantity
            or observation.aggregate_open_sell_quantity != snapshot.aggregate_open_sell_quantity
        ):
            raise ValueError("Paper exit observation and broker snapshot conflict.")


@dataclass(frozen=True, slots=True)
class PaperExitMarketEvidenceFacts(PaperExitCycleFacts):
    """Retain the existing quote/calendar limits for reporting-only assessment."""

    quote_at: datetime
    bid: Decimal
    ask: Decimal
    facts_started_at: datetime
    events_valid_until: datetime
    session_close_at: datetime
    broker_protection: BrokerProtectionFacts | None = None


@dataclass(frozen=True, slots=True)
class PaperExitDegradedFacts(PaperExitMarketEvidenceFacts):
    """Stale trade facts; never an executable exit observation."""


@dataclass(frozen=True, slots=True)
class PaperExitRequiredBlockedFacts:
    """A detected obligation, never executable market or broker authority."""

    setup_key: str
    plan_decision_hash: str
    symbol: str
    entry_client_order_id: str
    detected_at: datetime
    required_action: str

    def __post_init__(self) -> None:
        _require_aware(self.detected_at)
        if self.required_action not in {
            "EMERGENCY_EXIT",
            "EVENT_EXIT",
            "TIME_EXIT",
            "PROTECTIVE_TRIGGER_REVIEW",
        }:
            raise ValueError("Unsupported required exit obligation.")


@dataclass(frozen=True, slots=True)
class PaperExitClosedSessionFacts:
    """Fresh broker-only assessment; deliberately contains no current market claim."""

    setup_key: str
    plan_decision_hash: str
    entry_client_order_id: str
    broker_snapshot: PaperExitBrokerSnapshot
    clock_observed_at: datetime
    next_open: datetime
    entry_fills: tuple[EntryFillFact, ...]
    confirmed_protective_quantity: int
    confirmed_stop: Decimal | None
    emergency_exit_required: bool
    collection_started_at: datetime | None = None
    collection_started_monotonic: float | None = None
    collection_completed_monotonic: float | None = None

    def timing_is_current(self, *, now: datetime, monotonic_now: float) -> bool:
        """Process-local proof: never persist/replay monotonic clock readings.

        The 100ms skew allowance covers separately sampled clocks only; both
        clocks independently enforce the original five-second lifetime.
        """
        start = self.collection_started_at
        mono_start = self.collection_started_monotonic
        mono_end = self.collection_completed_monotonic
        if start is None or mono_start is None or mono_end is None:
            diagnostics.event("CLOSED_TIMING_MISSING")
            return False
        completed = self.broker_snapshot.observed_at
        timestamps = (now, start, completed, self.clock_observed_at, self.next_open)
        if any(value.tzinfo is None or value.utcoffset() is None for value in timestamps):
            diagnostics.event("CLOSED_TIMEZONE_INVALID")
            return False
        if not all(math.isfinite(value) for value in (mono_start, mono_end, monotonic_now)):
            diagnostics.event("CLOSED_MONOTONIC_INVALID")
            return False
        wall_duration = (completed - start).total_seconds()
        mono_duration = mono_end - mono_start
        checks = (
            (start <= completed <= now, "CLOSED_WALL_ORDER_INVALID"),
            (
                0 <= wall_duration < MAX_EXIT_FACT_AGE.total_seconds(),
                "CLOSED_COLLECTION_WALL_EXPIRED",
            ),
            (
                0 <= mono_duration < MAX_EXIT_FACT_AGE.total_seconds(),
                "CLOSED_COLLECTION_MONOTONIC_EXPIRED",
            ),
            (mono_end <= monotonic_now, "CLOSED_MONOTONIC_ORDER_INVALID"),
            (
                monotonic_now < mono_start + MAX_EXIT_FACT_AGE.total_seconds(),
                "CLOSED_CONSUME_MONOTONIC_EXPIRED",
            ),
            (abs(wall_duration - mono_duration) <= 0.1, "CLOSED_COLLECTION_CLOCK_SKEW"),
            (
                abs((now - start).total_seconds() - (monotonic_now - mono_start)) <= 0.1,
                "CLOSED_CONSUME_CLOCK_SKEW",
            ),
            (
                timedelta(0) <= completed - self.clock_observed_at < MAX_EXIT_FACT_AGE,
                "CLOSED_BROKER_CLOCK_AGE_INVALID",
            ),
            (now < start + MAX_EXIT_FACT_AGE, "CLOSED_CONSUME_WALL_EXPIRED"),
            (now < self.clock_observed_at + MAX_EXIT_FACT_AGE, "CLOSED_CLOCK_DEADLINE_EXPIRED"),
            (now < self.next_open, "CLOSED_NEXT_OPEN_REACHED"),
        )
        for passed, reason in checks:
            if not passed:
                diagnostics.event(
                    reason,
                    collection_ms=mono_duration * 1000,
                    collection_wall_ms=wall_duration * 1000,
                    consume_age_ms=(monotonic_now - mono_start) * 1000,
                    after_collection_ms=(monotonic_now - mono_end) * 1000,
                    clock_age_ms=(now - self.clock_observed_at).total_seconds() * 1000,
                    clock_skew_ms=((now - start).total_seconds() - (monotonic_now - mono_start))
                    * 1000,
                    limit_ms=MAX_EXIT_FACT_AGE.total_seconds() * 1000,
                )
                return False
        return True


@dataclass(frozen=True, slots=True)
class ProtectedExitAssessmentReport:
    """Validated ADR0027 facts as of an observation, never standing permission.

    Dormant since T2 (quote-midpoint pricing); kept on purpose, see the ADR0027
    T12 addendum before removing it.
    """

    observed_at: str
    valid_until: str
    symbols: tuple[str, ...]
    schema_version: int = 1
    status: str = "ACCEPTED"


@dataclass(frozen=True, slots=True)
class RequiredExitActionReport:
    symbol: str
    required_action: str
    detected_at: str
    dispatch_status: str = "EXIT_REQUIRED_BLOCKED"


@dataclass(frozen=True, slots=True)
class PaperExitSupervisorResult:
    recovered_exits: int = 0
    stable: bool = True
    reason_codes: tuple[str, ...] = ()
    exit_states: tuple[str, ...] = ()
    application_statuses: tuple[str, ...] = ()
    broker_calls: int = 0
    owned_plan_decision_hashes: tuple[str, ...] = ()
    unstable_plan_decision_hashes: tuple[str, ...] = ()
    clean_entry_placeholder_hashes: tuple[str, ...] = ()
    entry_valid_until: datetime | None = None
    degraded_symbols: tuple[str, ...] = ()
    # One symbol per DATA_LIMITED application status, in the same order.
    data_limited_symbols: tuple[str, ...] = ()
    protected_exit_assessment: ProtectedExitAssessmentReport | None = None
    required_exit_actions: tuple[RequiredExitActionReport, ...] = ()
    protection_observations: tuple[ProtectionObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class PaperRuntimeSafety:
    """Capabilities a concrete runtime must prove before the supervisor uses it.

    Defaults deliberately describe the current unintegrated persistence boundary.
    A deployment must not set these from configuration alone; they describe tested
    implementation properties of its recovery, checkpoint, and claim adapters.
    """

    recovery_hydrates_latest_execution: bool = False
    recovery_hydrates_outstanding_dispatches: bool = False
    ambiguous_submissions_lookup_first: bool = False
    exit_recovery_hydrates_latest_state: bool = False
    exit_recovery_hydrates_full_action_chain: bool = False
    exit_observation_source_is_typed: bool = False
    entry_exit_initialized_before_mutation: bool = False
    atomic_bootstrap_checkpoint: bool = False
    trigger_evaluated_before_claim: bool = False
    portfolio_claim_is_atomic: bool = False

    @property
    def safe_for_recovery(self) -> bool:
        return all(
            (
                self.recovery_hydrates_latest_execution,
                self.recovery_hydrates_outstanding_dispatches,
                self.ambiguous_submissions_lookup_first,
            )
        )

    @property
    def safe_for_new_claim(self) -> bool:
        return all(
            (
                self.safe_for_recovery,
                self.safe_for_exit_recovery,
                self.atomic_bootstrap_checkpoint,
                self.trigger_evaluated_before_claim,
                self.portfolio_claim_is_atomic,
            )
        )

    @property
    def safe_for_exit_recovery(self) -> bool:
        return all(
            (
                self.exit_recovery_hydrates_latest_state,
                self.exit_recovery_hydrates_full_action_chain,
                self.exit_observation_source_is_typed,
                self.entry_exit_initialized_before_mutation,
            )
        )


@dataclass(frozen=True, slots=True)
class WorkerCycleReport:
    mode: str
    status: str
    reason_codes: tuple[str, ...]
    recovered_intents: int
    claimed_new_intent: bool
    submission_attempted: bool
    review_states: tuple[str, ...]
    plan_only_evaluated: int = 0
    plan_only_published: int = 0
    discovery_source_count: int = 0
    discovery_nominated: int = 0
    discovery_assessed: int = 0
    discovery_pending: int = 0
    recovered_exits: int = 0
    exit_states: tuple[str, ...] = ()
    exit_application_statuses: tuple[str, ...] = ()
    exit_broker_calls: int = 0
    degraded_exit_symbols: tuple[str, ...] = ()
    data_limited_exit_symbols: tuple[str, ...] = ()
    protected_exit_assessment: ProtectedExitAssessmentReport | None = None
    required_exit_actions: tuple[RequiredExitActionReport, ...] = ()
    capability_assessment: ExitCapabilityAssessment | None = None
    planner_task_status: str | None = None
    planner_nomination_coverage_complete: bool | None = None
    # Owner decision 2: stale order-time data is a skipped cycle, not a failure.
    cycle_outcome: str | None = None
    stale_data: dict[str, object] | None = None


class PlanOnlyRunner(Protocol):
    def run_cycle(self, *, now: datetime) -> PlanOnlyCycleResult: ...


class QuoteSkipRecorder(Protocol):
    """Durable W-17 copy of a finished cycle's stale-data skips (signal_loss.py)."""

    def record(
        self, *, cycle_id: str, cycle_started_at: datetime, report_status: str,
        skips: tuple[dict[str, str], ...], required_exit_symbols: tuple[str, ...],
    ) -> object: ...


class PaperPreflightRunner(Protocol):
    """Reads account, market-session, and reconciliation truth in that order."""

    def run_preflight(self, *, now: datetime) -> PaperCyclePreflight: ...


class PaperRecoverySource(Protocol):
    """Hydrates nonterminal intents without creating a new intent."""

    def recoverable_work(self, *, now: datetime) -> PaperRecoveryBatch: ...


class PaperEntryRecoveryPreflightRunner(Protocol):
    def run_recovery_preflight(
        self,
        *,
        plan: PaperTradePlan,
        now: datetime,
    ) -> PaperCyclePreflight: ...


class PaperExitRecoverySource(Protocol):
    """Hydrates every latest nonterminal durable exit without broker reads."""

    def recoverable_exit_work(self, *, now: datetime) -> PaperExitRecoveryBatch: ...


class PaperExitObservationSource(Protocol):
    """Supplies coherent provider facts; unavailable facts are never invented."""

    def facts_for_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime
    ) -> (
        PaperExitCycleFacts
        | PaperExitClosedSessionFacts
        | PaperExitRequiredBlockedFacts
        | BrokerProtectionFacts
        | None
    ): ...


class PaperExitCycleBrokerReads(Protocol):
    """Account-wide broker reads shared by the plans of one exit-supervision cycle.

    Optional (W-35): a source exposing ``begin_exit_cycle()`` returns one of these;
    ``_run_exit_supervision`` owns it for exactly one cycle and passes it to each
    ``facts_for_exit`` call as ``cycle_reads``.
    """

    def invalidate(self) -> None: ...


class PaperExitApplicationRunner(Protocol):
    def recover_action_evidence(
        self,
        *,
        plan: PaperTradePlan,
        transition: PaperExitTransition,
        dispatches: tuple[JournaledExitDispatch, ...],
        gates: PaperExitApplicationGates,
    ) -> PaperExitApplicationResult: ...

    def record_broker_observations(
        self,
        *,
        broker_snapshot: PaperExitBrokerSnapshot,
        observed_at: datetime,
    ) -> tuple[str, ...]: ...

    def apply(
        self,
        *,
        plan: PaperTradePlan,
        previous_exit: PaperExit,
        transition: PaperExitTransition,
        broker_snapshot: PaperExitBrokerSnapshot,
        gates: PaperExitApplicationGates,
        now: datetime,
    ) -> PaperExitApplicationResult: ...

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
    ) -> PaperExitApplicationResult: ...

    def restore_after_terminal_full_exit(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        gates: PaperExitApplicationGates,
    ) -> PaperExitApplicationResult: ...

    def restore_after_terminal_exit_sell(
        self,
        *,
        plan: PaperTradePlan,
        exit: PaperExit,
        gates: PaperExitApplicationGates,
        closed: bool = False,
    ) -> PaperExitApplicationResult: ...


class PaperExitInitializer(Protocol):
    """Idempotently anchor a claimed plan in the durable exit journal."""

    def initialize_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, recorded_at: datetime
    ) -> object: ...


class PaperClaimSource(Protocol):
    """Claims at most one plan after durable readiness and recovery gates pass.

    Implementations must claim only after a provider-bound activation observation
    has passed the immutable plan trigger and must atomically exclude plans whose
    maximum notional exceeds either typed account cash or non-marginable buying
    power. The worker repeats the account check before it can activate.
    """

    def claim_next(
        self,
        *,
        now: datetime,
        submission_enabled: bool,
        account: AlpacaPaperAccount,
        checkpoint_id: UUID,
        known_terminal_recent_orders_snapshot_hash: str,
        recent_order_semantic_snapshot_hash: str,
        known_open_orders_snapshot_hash: str,
        portfolio_commitment_snapshot_hash: str,
        candidate_plan: PaperTradePlan,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        regular_session_open: bool,
        regular_session_close_at: datetime | None = None,
    ) -> PaperExecutionWork | None: ...


class PaperExecutionRunner(Protocol):
    def activate(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        now: datetime,
        regular_session_open: bool,
        activation_observation: ActivationObservation,
        regular_session_close_at: datetime | None = None,
        context_observed_at: datetime | None = None,
        portfolio_entry_valid_until: datetime | None = None,
    ) -> PaperExecutionWorkflowResult: ...

    def reconcile(
        self,
        *,
        plan: PaperTradePlan,
        execution: PaperExecution,
        gates: PaperExecutionGates,
        approval: ExecutionApproval,
        now: datetime,
    ) -> PaperExecutionWorkflowResult: ...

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
    ) -> PaperExecutionWorkflowResult: ...


class RejectedProtectiveStopResolverRunner(Protocol):
    def resolve_rejected_protective_stops(
        self, *, now: datetime
    ) -> RejectedProtectiveStopResolution: ...


class ProtectionReportingVerifier(Protocol):
    def reporting_context(self, *, now: datetime) -> ProtectionReportingContext | None: ...

    def verify(
        self,
        observations: tuple[ProtectionObservation, ...],
        *,
        checkpoint_id: UUID,
        checkpoint_hash: str,
        now: datetime,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class PaperWorkerRuntime:
    preflight: PaperPreflightRunner
    recovery: PaperRecoverySource
    claims: PaperClaimSource
    execution_workflow: PaperExecutionRunner
    exit_recovery: PaperExitRecoverySource | None = None
    exit_observations: PaperExitObservationSource | None = None
    exit_application_workflow: PaperExitApplicationRunner | None = None
    exit_initializer: PaperExitInitializer | None = None
    shadow_observer: ShadowObservationSource | None = None
    safety: PaperRuntimeSafety = PaperRuntimeSafety()
    close_callback: Callable[[], None] | None = None
    diagnostic_reason_codes: Callable[[], tuple[str, ...]] | None = None
    entry_recovery_preflight: PaperEntryRecoveryPreflightRunner | None = None
    protection_reporting_verifier: ProtectionReportingVerifier | None = None
    rejected_stop_resolver: RejectedProtectiveStopResolverRunner | None = None

    def close(self) -> None:
        if self.close_callback is not None:
            self.close_callback()


class ShadowObservationSource(Protocol):
    """Authority-free observer invoked from an already reconciled Paper cycle."""

    def observe(self, *, preflight: PaperCyclePreflight, now: datetime) -> None: ...

    def record_failure(self, *, observed_at: datetime) -> None: ...


class WorkerRuntimeFactory(Protocol):
    def create_plan_only(self, settings: Settings) -> PlanOnlyRunner: ...

    def create_paper(
        self, settings: Settings, *, order_submission_enabled: bool
    ) -> PaperWorkerRuntime: ...


def worker_mode(settings: Settings) -> WorkerMode:
    """Classify only validated settings; no client or database is constructed."""
    settings.validate()
    if not settings.provider_connectivity_enabled:
        return WorkerMode.DISABLED
    if not settings.paper_order_submission_enabled:
        return WorkerMode.PLAN_ONLY
    if settings.app_env != "paper":
        raise ValueError("Autonomous Paper mode requires APP_ENV=paper.")
    return WorkerMode.PAPER


def run_worker_cycle(
    *,
    settings: Settings,
    factory: WorkerRuntimeFactory,
    now: datetime,
    clock: Callable[[], datetime] | None = None,
) -> WorkerCycleReport:
    """Run exactly one cycle and convert runtime failures to a sanitized report."""
    try:
        _require_aware(now)
        mode = worker_mode(settings)
        if mode is WorkerMode.DISABLED:
            return _report(mode, WorkerCycleStatus.IDLE, ("CONNECTIVITY_DISABLED",))
        if mode is WorkerMode.PLAN_ONLY:
            return _run_plan_only(factory.create_plan_only(settings), mode, now)
        runtime = factory.create_paper(
            settings,
            order_submission_enabled=settings.paper_order_submission_enabled,
        )
        try:
            with diagnostics.worker_phases() as phase:
                report = _run_paper_cycle(
                    runtime,
                    settings,
                    now,
                    clock or (lambda: datetime.now(UTC)),
                    phase=phase,
                )
            if runtime.diagnostic_reason_codes is not None:
                report = replace(
                    report,
                    reason_codes=tuple(
                        dict.fromkeys(
                            (
                                *report.reason_codes,
                                *runtime.diagnostic_reason_codes(),
                            )
                        )
                    ),
                )
            return report
        finally:
            runtime.close()
    except Exception as error:
        diagnostics.worker_cycle_exception(error)
        return _report(
            WorkerMode.DISABLED,
            WorkerCycleStatus.FAILED_CLOSED,
            ("WORKER_CYCLE_FAILED",),
        )


def _run_plan_only(runner: PlanOnlyRunner, mode: WorkerMode, now: datetime) -> WorkerCycleReport:
    result = runner.run_cycle(now=now)
    if result.submission_attempted:
        return _report(
            mode,
            WorkerCycleStatus.FAILED_CLOSED,
            ("PLAN_ONLY_SUBMISSION_VIOLATION",),
        )
    status = WorkerCycleStatus.PLAN_ONLY_COMPLETE
    reasons: tuple[str, ...] = ()
    task_status = "COMPLETE"
    if result.unresolved_failure:
        status = WorkerCycleStatus.FAILED_CLOSED
        reasons = ("PLAN_ONLY_UNRESOLVED_FAILURE",)
        task_status = "FAILED"
    elif result.strategy_frozen:
        status = WorkerCycleStatus.IDLE
        reasons = ("PAPER_STRATEGY_FROZEN",)
        task_status = "FROZEN"
    elif result.already_processed:
        status = WorkerCycleStatus.IDLE
        reasons = ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    elif result.retry_deferred or result.discovery_pending:
        status = WorkerCycleStatus.IDLE
        reasons = ("PLAN_ONLY_RETRY_DEFERRED",) if result.retry_deferred else ()
        task_status = "PROGRESS"
    if not result.nomination_coverage_complete:
        reasons += ("PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",)
    reasons += result.degraded_reason_codes
    return WorkerCycleReport(
        mode=mode.value,
        status=status.value,
        reason_codes=reasons,
        recovered_intents=0,
        claimed_new_intent=False,
        submission_attempted=False,
        review_states=(),
        plan_only_evaluated=result.evaluated,
        plan_only_published=result.published,
        discovery_source_count=result.discovery_source_count,
        discovery_nominated=result.discovery_nominated,
        discovery_assessed=result.discovery_assessed,
        discovery_pending=result.discovery_pending,
        planner_task_status=task_status,
        planner_nomination_coverage_complete=result.nomination_coverage_complete,
    )


def _run_paper_cycle(
    runtime: PaperWorkerRuntime,
    settings: Settings,
    now: datetime,
    clock: Callable[[], datetime],
    *,
    phase: Callable[[str], None] = lambda _name: None,
) -> WorkerCycleReport:
    if not runtime.safety.safe_for_recovery:
        return _report(
            WorkerMode.PAPER,
            WorkerCycleStatus.BLOCKED,
            ("DURABLE_RECOVERY_NOT_INTEGRATED",),
        )
    if not runtime.safety.safe_for_exit_recovery:
        return _report(
            WorkerMode.PAPER,
            WorkerCycleStatus.BLOCKED,
            ("DURABLE_EXIT_RECOVERY_NOT_INTEGRATED",),
        )
    if (
        runtime.exit_recovery is None
        or runtime.exit_observations is None
        or runtime.exit_application_workflow is None
        or runtime.exit_initializer is None
    ):
        return _report(
            WorkerMode.PAPER,
            WorkerCycleStatus.BLOCKED,
            ("EXIT_RECOVERY_RUNTIME_MISSING",),
        )

    phase("cycle_entry_protection")
    early_entry_results = _protect_entries_before_exit_supervision(
        runtime=runtime, settings=settings, now=now,
    )

    phase("cycle_exit_supervision")
    exit_result = _run_exit_supervision(
        recovery=runtime.exit_recovery,
        observations=runtime.exit_observations,
        application=runtime.exit_application_workflow,
        settings=settings,
        now=now,
        clock=clock,
    )
    if runtime.rejected_stop_resolver is not None:
        # PS-102: before the preflight reads known-open orders. No new phase
        # token (the diagnostic stage set is a host wire contract).
        _resolve_rejected_protective_stops(runtime.rejected_stop_resolver, now)

    phase("cycle_entry_preflight")
    try:
        preflight = runtime.preflight.run_preflight(now=now)
    except Exception:
        if exit_result.broker_calls:
            # This cycle's exit supervision just sent/confirmed broker orders.
            # The preflight reads journal-known orders through the cycle start,
            # so the broker read it takes afterwards can list an exit order the
            # bounded journal read cannot yet verify, and the checkpoint draft
            # refuses the mismatch. That is the expected fail-closed transient
            # of an advancing exit chain: no entry work this cycle, retry next.
            return _with_exit_result(
                _report(
                    WorkerMode.PAPER,
                    WorkerCycleStatus.BLOCKED,
                    tuple(
                        dict.fromkeys(
                            (ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS, *exit_result.reason_codes)
                        )
                    ),
                ),
                exit_result,
            )
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.FAILED_CLOSED,
                tuple(dict.fromkeys(("ENTRY_PREFLIGHT_FAILED", *exit_result.reason_codes))),
            ),
            exit_result,
        )
    gates = _execution_gates(settings, preflight)
    approval = ExecutionApproval(ApprovalStatus.NOT_REQUIRED)

    phase("cycle_entry_recovery")
    recovery = runtime.recovery.recoverable_work(now=now)
    recovered_entry_items = recovery.work_items
    for work in recovered_entry_items:
        runtime.exit_initializer.initialize_exit(
            plan=work.plan,
            exit=new_paper_exit(work.plan),
            recorded_at=now,
        )
    exit_owned_plans = frozenset(exit_result.owned_plan_decision_hashes)
    work_items = tuple(
        work for work in recovered_entry_items if work.plan.decision_hash not in exit_owned_plans
    )
    if recovery.blocked_dispatch_count:
        return _with_exit_result(
            WorkerCycleReport(
                mode=WorkerMode.PAPER.value,
                status=WorkerCycleStatus.BLOCKED.value,
                reason_codes=("UNSUPPORTED_OUTSTANDING_DISPATCH_BLOCKED",),
                recovered_intents=len(work_items),
                claimed_new_intent=False,
                submission_attempted=False,
                review_states=tuple(item.execution.state.value for item in work_items),
            ),
            exit_result,
        )
    recovery_results: list[PaperExecutionWorkflowResult] = []
    refused_recovery_states: list[str] = []
    recovery_preflight_codes: list[str] = []
    for work in work_items:
        recovery_preflight = preflight
        if any(
            dispatch.command.kind is CommandKind.SUBMIT_ENTRY and dispatch.should_dispatch
            for dispatch in work.recovery_dispatches
        ):
            recovery_preflight = PaperCyclePreflight(
                reason_codes=("ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",),
            )
            if runtime.entry_recovery_preflight is not None:
                try:
                    recovery_preflight = runtime.entry_recovery_preflight.run_recovery_preflight(
                        plan=work.plan,
                        now=now,
                    )
                except Exception as error:
                    # PS-107: the cause was swallowed silently. Record only the
                    # exception class chain and code locations (no message,
                    # payload or provider text), and name the sub-reason.
                    diagnostics.worker_cycle_exception(error)
                    recovery_preflight = PaperCyclePreflight(
                        reason_codes=(
                            "ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",
                            "ENTRY_RECOVERY_CONTEXT_EXCEPTION",
                        ),
                    )
            if recovery_preflight.candidate_plan != work.plan:
                # Keep the preflight's own (bounded, validated) reason codes so
                # the sub-cause stays visible in the cycle report.
                recovery_preflight = PaperCyclePreflight(
                    reason_codes=tuple(dict.fromkeys((
                        "ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",
                        *recovery_preflight.reason_codes,
                    ))),
                )
            if not exit_result.stable and (
                not exit_result.unstable_plan_decision_hashes
                or any(
                    identity != work.plan.decision_hash
                    for identity in exit_result.unstable_plan_decision_hashes
                )
                or work.plan.decision_hash not in exit_result.clean_entry_placeholder_hashes
            ):
                recovery_preflight = replace(
                    recovery_preflight,
                    exposure_eligible=False,
                    reason_codes=(
                        *recovery_preflight.reason_codes,
                        "OTHER_EXIT_REQUIRES_ATTENTION",
                    ),
                )
            recovery_preflight_codes.extend(recovery_preflight.reason_codes)
        early = early_entry_results.get(work.plan.decision_hash)
        if early is not None:
            # PS-091: this entry's protection already ran before exit supervision
            # this cycle. Reuse that result: one entry read and at most one
            # protection dispatch per plan per cycle; the next cycle reconciles
            # anything that changed since.
            recovery_results.append(early)
            continue
        try:
            if work.recovery_dispatches:
                result = runtime.execution_workflow.recover_entry_dispatches(
                    plan=work.plan,
                    execution=work.execution,
                    dispatches=work.recovery_dispatches,
                    regular_session_open=recovery_preflight.market_session_open,
                    regular_session_close_at=recovery_preflight.market_session_close_at,
                    context_observed_at=recovery_preflight.broker_observed_at,
                    portfolio_entry_valid_until=exit_result.entry_valid_until,
                    gates=_execution_gates(settings, recovery_preflight),
                    approval=approval,
                    now=now,
                )
            else:
                result = runtime.execution_workflow.reconcile(
                    plan=work.plan,
                    execution=work.execution,
                    gates=gates,
                    approval=approval,
                    now=now,
                )
        except Exception as error:
            # PS-106: one plan's refused journal write (its transaction rolled
            # back) must not fail the cycle for every plan. That plan stays
            # fail closed: BLOCKED, attention required, no new entries.
            diagnostics.worker_cycle_exception(error)
            refused_recovery_states.append(work.execution.state.value)
            continue
        recovery_results.append(result)

    review_states = (
        *(result.execution.state.value for result in recovery_results),
        *refused_recovery_states,
    )
    if work_items:
        recovery_safe = not refused_recovery_states and all(
            _recovery_is_stable(result) for result in recovery_results
        )
        combined_safe = recovery_safe and exit_result.stable
        protected_and_observational = combined_safe and all(
            _execution_is_fully_protected(result.execution)
            and not result.entry_submission_attempted
            for result in recovery_results
        )
        if not protected_and_observational:
            return _with_exit_result(
                WorkerCycleReport(
                    mode=WorkerMode.PAPER.value,
                    status=(
                        WorkerCycleStatus.RECOVERY_COMPLETE.value
                        if combined_safe
                        else WorkerCycleStatus.BLOCKED.value
                    ),
                    reason_codes=(
                        ("EXISTING_INTENTS_RECOVERED",)
                        if combined_safe
                        else tuple(
                            dict.fromkeys(
                                (
                                    *(
                                        ()
                                        if recovery_safe
                                        else ("EXISTING_INTENT_REQUIRES_ATTENTION",)
                                    ),
                                    *(
                                        (ENTRY_RECOVERY_JOURNAL_REFUSED,)
                                        if refused_recovery_states
                                        else ()
                                    ),
                                    *exit_result.reason_codes,
                                    *recovery_preflight_codes,
                                    *(
                                        code
                                        for result in recovery_results
                                        for code in result.protection_recovery_codes
                                    ),
                                )
                            )
                        )
                    ),
                    recovered_intents=len(work_items),
                    claimed_new_intent=False,
                    submission_attempted=any(
                        result.entry_submission_attempted for result in recovery_results
                    ),
                    review_states=review_states,
                ),
                exit_result,
            )
        phase("cycle_post_recovery_preflight")
        try:
            preflight = runtime.preflight.run_preflight(now=now)
        except Exception:
            return _with_exit_result(
                WorkerCycleReport(
                    mode=WorkerMode.PAPER.value,
                    status=WorkerCycleStatus.FAILED_CLOSED.value,
                    reason_codes=("POST_RECOVERY_ENTRY_PREFLIGHT_FAILED",),
                    recovered_intents=len(work_items),
                    claimed_new_intent=False,
                    submission_attempted=False,
                    review_states=review_states,
                ),
                exit_result,
            )
        gates = _execution_gates(settings, preflight)

    phase("cycle_research_observation")
    _observe_shadow(runtime=runtime, preflight=preflight, now=now)
    phase("cycle_entry_claim")

    if not exit_result.stable:
        report = _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.BLOCKED,
                exit_result.reason_codes or ("EXISTING_EXIT_REQUIRES_ATTENTION",),
            ),
            exit_result,
        )
        return replace(
            report,
            capability_assessment=_limited_capability_report(
                runtime,
                preflight,
                exit_result,
                clock=clock,
            ),
        )

    if not runtime.safety.safe_for_new_claim:
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.BLOCKED,
                ("SAFE_NEW_CLAIM_NOT_INTEGRATED",),
            ),
            exit_result,
        )

    if not preflight.safe_for_new_entry or not _preflight_snapshot_fresh(preflight, now):
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.BLOCKED,
                _preflight_reason_codes(preflight, now),
            ),
            exit_result,
        )

    account = preflight.account
    checkpoint_id = preflight.checkpoint_id
    known_orders_hash = preflight.known_terminal_recent_orders_snapshot_hash
    recent_orders_hash = preflight.recent_order_semantic_snapshot_hash
    known_open_orders_hash = preflight.known_open_orders_snapshot_hash
    portfolio_commitment_hash = preflight.portfolio_commitment_snapshot_hash
    candidate_plan = preflight.candidate_plan
    if (
        account is None
        or checkpoint_id is None
        or candidate_plan is None
        or known_orders_hash is None
        or recent_orders_hash is None
        or known_open_orders_hash is None
        or portfolio_commitment_hash is None
    ):
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.BLOCKED,
                ("ACCOUNT_SNAPSHOT_MISSING",),
            ),
            exit_result,
        )
    if exit_result.entry_valid_until is not None:
        claim_at = clock()
        if not now <= claim_at < exit_result.entry_valid_until:
            return _with_exit_result(
                _report(
                    WorkerMode.PAPER,
                    WorkerCycleStatus.BLOCKED,
                    ("PROTECTED_EXIT_DEGRADATION_EXPIRED",),
                ),
                exit_result,
            )
    try:
        claimed = runtime.claims.claim_next(
            now=now,
            submission_enabled=settings.paper_order_submission_enabled,
            account=account,
            checkpoint_id=checkpoint_id,
            known_terminal_recent_orders_snapshot_hash=known_orders_hash,
            recent_order_semantic_snapshot_hash=recent_orders_hash,
            known_open_orders_snapshot_hash=known_open_orders_hash,
            portfolio_commitment_snapshot_hash=portfolio_commitment_hash,
            candidate_plan=candidate_plan,
            gates=gates,
            approval=approval,
            regular_session_open=preflight.market_session_open,
            regular_session_close_at=preflight.market_session_close_at,
        )
    except EntryClaimGateBlocked:
        # Gate-blocked plan: no claim, no order; exits already ran this cycle.
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.BLOCKED,
                ("EXPOSURE_INELIGIBLE",),
            ),
            exit_result,
        )
    if claimed is None:
        return _with_exit_result(
            _report(
                WorkerMode.PAPER,
                WorkerCycleStatus.IDLE,
                ("NO_TRIGGERED_PLAN",),
            ),
            exit_result,
        )
    phase("cycle_entry_execution")
    runtime.exit_initializer.initialize_exit(
        plan=claimed.plan,
        exit=new_paper_exit(claimed.plan),
        recorded_at=now,
    )
    if claimed.plan.decision_hash in exit_owned_plans:
        return _with_exit_result(
            WorkerCycleReport(
                mode=WorkerMode.PAPER.value,
                status=WorkerCycleStatus.FAILED_CLOSED.value,
                reason_codes=("CLAIM_SOURCE_EXIT_OWNERSHIP_VIOLATION",),
                recovered_intents=0,
                claimed_new_intent=True,
                submission_attempted=False,
                review_states=(claimed.execution.state.value,),
            ),
            exit_result,
        )
    if not _account_allows_plan(account, claimed.plan):
        return _with_exit_result(
            WorkerCycleReport(
                mode=WorkerMode.PAPER.value,
                status=WorkerCycleStatus.FAILED_CLOSED.value,
                reason_codes=("CLAIM_SOURCE_ACCOUNT_POLICY_VIOLATION",),
                recovered_intents=0,
                claimed_new_intent=True,
                submission_attempted=False,
                review_states=(claimed.execution.state.value,),
            ),
            exit_result,
        )
    observation = claimed.activation_observation
    if observation is None:
        return _with_exit_result(
            WorkerCycleReport(
                mode=WorkerMode.PAPER.value,
                status=WorkerCycleStatus.FAILED_CLOSED.value,
                reason_codes=("CLAIMED_ACTIVATION_EVIDENCE_MISSING",),
                recovered_intents=0,
                claimed_new_intent=True,
                submission_attempted=False,
                review_states=(claimed.execution.state.value,),
            ),
            exit_result,
        )
    activation_delay = observation.observed_at - now
    if not timedelta(0) <= activation_delay <= MAX_PREFLIGHT_AGE:
        return _with_exit_result(
            WorkerCycleReport(
                mode=WorkerMode.PAPER.value,
                status=WorkerCycleStatus.FAILED_CLOSED.value,
                reason_codes=("CLAIMED_ACTIVATION_RECEIVE_TIME_INVALID",),
                recovered_intents=0,
                claimed_new_intent=True,
                submission_attempted=False,
                review_states=(claimed.execution.state.value,),
            ),
            exit_result,
        )
    result = runtime.execution_workflow.activate(
        plan=claimed.plan,
        execution=claimed.execution,
        gates=gates,
        approval=approval,
        now=observation.observed_at,
        regular_session_open=preflight.market_session_open,
        activation_observation=observation,
        regular_session_close_at=preflight.market_session_close_at,
        context_observed_at=preflight.broker_observed_at,
        portfolio_entry_valid_until=exit_result.entry_valid_until,
    )
    return _with_exit_result(
        WorkerCycleReport(
            mode=WorkerMode.PAPER.value,
            status=WorkerCycleStatus.PAPER_CYCLE_COMPLETE.value,
            reason_codes=(
                () if not result.review.eligibility_reasons else ("ENTRY_WORKFLOW_REVIEW_REQUIRED",)
            ),
            recovered_intents=0,
            claimed_new_intent=True,
            submission_attempted=result.entry_submission_attempted,
            review_states=(result.execution.state.value,),
        ),
        exit_result,
    )


_EARLY_PROTECTION_STATES = frozenset({
    PaperExecutionState.SUBMITTED,
    PaperExecutionState.PARTIALLY_FILLED,
    PaperExecutionState.FILLED,
    PaperExecutionState.CANCEL_PENDING,
    PaperExecutionState.CANCELED,
    PaperExecutionState.EXPIRED,
})


def _entry_may_need_initial_protection(work: PaperExecutionWork) -> bool:
    """An acknowledged entry whose broker fill may still lack its initial stop.

    Only risk-reducing entry work qualifies: a working order (a fill may have
    landed since the last cycle) or a journaled fill above its confirmed stop.
    A SUBMIT_ENTRY dispatch, an uncertain or quarantined entry, and a fully
    protected entry keep their place after exit supervision.
    """
    execution = work.execution
    if any(
        dispatch.command.kind is CommandKind.SUBMIT_ENTRY
        for dispatch in work.recovery_dispatches
    ):
        return False
    if (
        not execution.submission_requested
        or execution.broker_order_id is None
        or execution.state not in _EARLY_PROTECTION_STATES
        or execution.discrepancy_codes
    ):
        return False
    return execution.state in {
        PaperExecutionState.SUBMITTED,
        PaperExecutionState.PARTIALLY_FILLED,
        PaperExecutionState.CANCEL_PENDING,
    } or execution.filled_quantity > execution.protected_quantity


def _exit_awaits_entry_protection(work: PaperExitRecoveryWork) -> bool:
    """The durable exit still leaves initial protection to the entry owner.

    The same exit preconditions as ``initial_protection_pending``: the pristine
    AWAITING_ENTRY_TERMINAL owner with no exit command, chain or discrepancy.
    """
    exit = work.exit
    return bool(
        exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL
        and not exit.frozen_entry_fills
        and exit.pending_command_id is None
        and not exit.discrepancy_codes
        and not work.dispatches
        and not work.transition.commands
        and not _exit_owns_execution(work, exit.phase.value)
    )


def _resolve_rejected_protective_stops(
    resolver: RejectedProtectiveStopResolverRunner, now: datetime,
) -> RejectedProtectiveStopResolution | None:
    """PS-102: close legacy refused entry stops on a read-only absence proof.

    Best effort: a failure changes nothing durable (each close is its own
    transaction), and the preflight that follows still fails closed on any
    stop that stays unresolved.
    """
    try:
        return resolver.resolve_rejected_protective_stops(now=now)
    except Exception:
        return None


def _protect_entries_before_exit_supervision(
    *, runtime: PaperWorkerRuntime, settings: Settings, now: datetime,
) -> dict[str, PaperExecutionWorkflowResult]:
    """PS-091: place a filled entry's initial GTC stop before exit supervision.

    A buy that fills between cycles used to wait for exit supervision, which
    can only report INITIAL_PROTECTION_PENDING for it, before entry recovery
    placed the stop (~38-41 s fill-to-stop on every entry). This pass runs the
    same journal-first entry workflow (read by broker order ID, journal the
    observation and the ENSURE_PROTECTIVE_STOP intent, then dispatch it; a SENT
    stop is resolved by lookup only) for entries the exit does not own yet.

    It never submits an entry, never changes stop price or quantity rules, and
    reads only settings gates (protection is risk-reducing). Any failure leaves
    the work to the ordinary recovery after exit supervision, which hydrates the
    journal again and resumes by lookup.
    """
    exit_recovery = runtime.exit_recovery
    if exit_recovery is None or runtime.exit_initializer is None:
        return {}
    results: dict[str, PaperExecutionWorkflowResult] = {}
    try:
        batch = runtime.recovery.recoverable_work(now=now)
        if batch.blocked_dispatch_count:
            return {}
        candidates = tuple(
            work for work in batch.work_items if _entry_may_need_initial_protection(work)
        )
        if not candidates:
            return {}
        exits = {
            work.plan.decision_hash: work
            for work in exit_recovery.recoverable_exit_work(now=now).work_items
        }
        gates = _execution_gates(
            settings, PaperCyclePreflight(reason_codes=("ENTRY_PROTECTION_BEFORE_EXIT",)),
        )
        approval = ExecutionApproval(ApprovalStatus.NOT_REQUIRED)
        for work in candidates:
            exit_work = exits.get(work.plan.decision_hash)
            if (
                exit_work is None
                or exit_work.plan != work.plan
                or not _exit_awaits_entry_protection(exit_work)
            ):
                continue
            try:
                if work.recovery_dispatches:
                    result = runtime.execution_workflow.recover_entry_dispatches(
                        plan=work.plan,
                        execution=work.execution,
                        dispatches=work.recovery_dispatches,
                        gates=gates,
                        approval=approval,
                        now=now,
                    )
                else:
                    result = runtime.execution_workflow.reconcile(
                        plan=work.plan,
                        execution=work.execution,
                        gates=gates,
                        approval=approval,
                        now=now,
                    )
            except Exception as error:
                # PS-106: per plan; the ordinary recovery retries (and isolates) it.
                diagnostics.worker_cycle_exception(error)
                continue
            results[work.plan.decision_hash] = result
    except Exception as error:
        diagnostics.worker_cycle_exception(error)
        return {}
    return results


def _observe_shadow(
    *, runtime: PaperWorkerRuntime, preflight: PaperCyclePreflight, now: datetime
) -> None:
    observer = runtime.shadow_observer
    if observer is None:
        return
    try:
        observer.observe(preflight=preflight, now=now)
    except Exception as error:
        # Shadow evidence grants no execution authority and must never interrupt
        # the real Paper safety path.  Its concrete adapter durably records the
        # failure so an evidence outage is visible and remains fail-closed; the
        # sanitized reason goes to the diagnostics log (never raises).
        diagnostics.shadow_evidence_failed(error)
        try:
            observer.record_failure(observed_at=now)
        except Exception:
            return


def _run_exit_supervision(
    *,
    recovery: PaperExitRecoverySource,
    observations: PaperExitObservationSource,
    application: PaperExitApplicationRunner,
    settings: Settings,
    now: datetime,
    clock: Callable[[], datetime],
) -> PaperExitSupervisorResult:
    batch = recovery.recoverable_exit_work(now=now)
    if not batch.work_items:
        return PaperExitSupervisorResult()
    # W-35: one shared positions + clock read per cycle (re-read when too old for
    # a later plan). Owned by this call only; dropped when the cycle ends.
    cycle_reads = _begin_exit_cycle_reads(observations)

    def observe(
        work: PaperExitRecoveryWork, at: datetime,
    ) -> (
        PaperExitCycleFacts
        | PaperExitClosedSessionFacts
        | PaperExitRequiredBlockedFacts
        | BrokerProtectionFacts
        | None
    ):
        if cycle_reads is None:
            return observations.facts_for_exit(plan=work.plan, exit=work.exit, now=at)
        return observations.facts_for_exit(  # type: ignore[call-arg]
            plan=work.plan, exit=work.exit, now=at, cycle_reads=cycle_reads,
        )

    def broker_may_have_changed() -> None:
        # Conservative: after any exit command path could have reached the broker,
        # later plans in this cycle never use the pre-command positions read.
        if cycle_reads is not None:
            cycle_reads.invalidate()

    states: list[str] = []
    statuses: list[str] = []
    codes: list[str] = []
    broker_calls = 0
    all_stable = True
    stable_plans: set[str] = set()
    clean_placeholders: set[str] = set()
    degraded_symbols: list[str] = []
    data_limited_symbols: list[str] = []
    degraded_observed_at: list[datetime] = []
    entry_deadlines: list[datetime] = []
    required_exit_actions: list[RequiredExitActionReport] = []
    protection_observations: list[ProtectionObservation] = []
    gates = PaperExitApplicationGates(
        provider_connectivity_enabled=settings.provider_connectivity_enabled,
        paper_order_submission_enabled=settings.paper_order_submission_enabled,
    )
    for work in batch.work_items:
        states.append(work.exit.phase.value)
        if (
            work.dispatches
            and work.transition.commands
            and work.transition.commands[0].action_evidence is not None
            and any(
                item.should_dispatch or item.requires_lookup or item.compensation_required
                for item in work.dispatches
            )
        ):
            # Recovery cannot be hidden behind a stale/missing-trade source branch.
            recovered = application.recover_action_evidence(
                plan=work.plan,
                transition=work.transition,
                dispatches=work.dispatches,
                gates=gates,
            )
            broker_may_have_changed()
            broker_calls += recovered.broker_calls
            all_stable = False
            states[-1] = recovered.exit.phase.value
            statuses.append(recovered.status.value)
            codes.extend(recovered.discrepancy_codes or ("EXISTING_EXIT_ACTION_CHAIN_ADVANCED",))
            continue
        clean_placeholder = (
            _clean_entry_placeholder(work.exit, work.plan)
            and _clean_entry_placeholder(work.previous_exit, work.plan)
            and not work.dispatches
            and not work.transition.commands
        )
        facts = observe(work, now)
        if facts is None:
            if clean_placeholder:
                clean_placeholders.add(work.plan.decision_hash)
            all_stable = False
            statuses.append(ExitApplicationStatus.BLOCKED.value)
            codes.append("EXIT_FACTS_UNAVAILABLE")
            continue
        if isinstance(facts, PaperExitRequiredBlockedFacts):
            all_stable = False
            statuses.append(ExitApplicationStatus.BLOCKED.value)
            if (
                facts.setup_key != work.plan.setup_key
                or facts.plan_decision_hash != work.plan.decision_hash
                or facts.symbol != work.plan.symbol
                or facts.entry_client_order_id != work.exit.entry_client_order_id
                or not now <= facts.detected_at <= clock()
            ):
                codes.append("EXIT_REQUIRED_EVIDENCE_INVALID")
            else:
                codes.append("EXIT_REQUIRED_BLOCKED")
                required_exit_actions.append(
                    RequiredExitActionReport(
                        facts.symbol,
                        facts.required_action,
                        facts.detected_at.isoformat(),
                    )
                )
            continue
        if isinstance(facts, BrokerProtectionFacts):
            # This type has no executable observation and must never reach apply/claim.
            all_stable = False
            proof = broker_protection_observation(work, facts, now=clock())
            if proof is None:
                statuses.append(ExitApplicationStatus.BLOCKED.value)
                codes.append("EXIT_FACTS_UNAVAILABLE")
                continue
            journal_codes = application.record_broker_observations(
                broker_snapshot=facts.broker_snapshot,
                observed_at=facts.broker_snapshot.observed_at,
            )
            if journal_codes:
                statuses.append(ExitApplicationStatus.BLOCKED.value)
                codes.extend(journal_codes)
            else:
                statuses.append("DATA_LIMITED")
                data_limited_symbols.append(work.plan.symbol)
                codes.append("PROTECTED_DATA_LIMITED")
                protection_observations.append(proof)
            continue
        if isinstance(facts, PaperExitDegradedFacts):
            deadline, degraded_codes = _degraded_exit_assessment(work, facts, now)
            reporting_proof = protection_observation(work, facts, limited=True)
            if degraded_codes and reporting_proof is not None:
                journal_codes = application.record_broker_observations(
                    broker_snapshot=facts.broker_snapshot,
                    observed_at=facts.broker_snapshot.observed_at,
                )
                all_stable = False
                if journal_codes:
                    statuses.append(ExitApplicationStatus.BLOCKED.value)
                    codes.extend(journal_codes)
                else:
                    statuses.append("DATA_LIMITED")
                    data_limited_symbols.append(work.plan.symbol)
                    codes.append("PROTECTED_DATA_LIMITED")
                    protection_observations.append(reporting_proof)
                continue
            if not degraded_codes:
                degraded_codes = application.record_broker_observations(
                    broker_snapshot=facts.broker_snapshot,
                    observed_at=facts.broker_snapshot.observed_at,
                )
            if degraded_codes or deadline is None:
                all_stable = False
                statuses.append(ExitApplicationStatus.BLOCKED.value)
                codes.extend(degraded_codes or ("PROTECTED_EXIT_DEGRADATION_INVALID",))
            else:
                # Broker observations are journaled, but no exit lifecycle event is
                # advanced. The durable last full observation bounds restart/replay.
                statuses.append("DEGRADED")
                stable_plans.add(work.plan.decision_hash)
                degraded_symbols.append(work.plan.symbol)
                degraded_observed_at.append(facts.observation.observed_at)
                entry_deadlines.append(deadline)
                codes.append("PROTECTED_EXIT_TRADE_STALE")
                if reporting_proof is not None:
                    protection_observations.append(reporting_proof)
            continue
        if isinstance(facts, PaperExitClosedSessionFacts):
            closed_codes = _closed_local_assessment(work, facts, recovery, observations, clock)
            if closed_codes == ("CLOSED_SESSION_FACTS_INVALID",) and _closed_refresh_due(
                facts, now=clock(), monotonic_now=time.monotonic(),
            ):
                # One new, complete collection; never freshen old timestamps. A session
                # change or failed refresh cannot enter the dynamic exit path this cycle.
                refreshed = observe(work, clock())
                if isinstance(refreshed, PaperExitClosedSessionFacts):
                    facts = refreshed
                    closed_codes = _closed_local_assessment(
                        work, facts, recovery, observations, clock,
                    )
            if (
                closed_codes
                and "CLOSED_SESSION_FACTS_INVALID" not in closed_codes
                and closed_exit_sell_protection_restore_required(work, facts)
                and _closed_restore_inputs_current(work, facts, recovery, clock)
            ):
                # W-42 / PS-108: the exit sell ended (canceled, expired, rejected)
                # with shares no stop covers. The one closed-session order: the
                # journaled GTC stop at the last confirmed price for exactly those
                # shares. Runs even with the emergency flag set (owner Q4).
                journal_codes = application.record_broker_observations(
                    broker_snapshot=facts.broker_snapshot,
                    observed_at=facts.broker_snapshot.observed_at,
                )
                all_stable = False
                if journal_codes:
                    statuses.append(ExitApplicationStatus.BLOCKED.value)
                    codes.extend((*journal_codes, "UNPROTECTED_POSITION"))
                    continue
                restored = application.restore_after_terminal_exit_sell(
                    plan=work.plan, exit=work.exit, gates=gates, closed=True,
                )
                broker_may_have_changed()
                broker_calls += restored.broker_calls
                states[-1] = restored.exit.phase.value
                statuses.append(restored.status.value)
                if (
                    restored.status is ExitApplicationStatus.APPLIED
                    and restored.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
                ):
                    codes.append(CLOSED_SESSION_PROTECTION_RESTORED)
                else:
                    # Failure names the real cause: unprotected_position pages.
                    # A rejected restore spends its key: no retry (owner Q6).
                    codes.extend((*restored.discrepancy_codes, "UNPROTECTED_POSITION"))
                continue
            if not closed_codes or set(closed_codes) <= CLOSED_SESSION_WARNING_CODES:
                # A clean or warning-only assessment journals the broker facts.
                closed_codes = application.record_broker_observations(
                    broker_snapshot=facts.broker_snapshot,
                    observed_at=facts.broker_snapshot.observed_at,
                )
                if not closed_codes:
                    closed_codes = _closed_exit_assessment_codes(
                        work,
                        facts,
                        clock(),
                        stage="closed_post_journal",
                    )
            if closed_codes:
                if "CLOSED_SESSION_FACTS_INVALID" not in closed_codes and (
                    _closed_position_uncovered(work, facts)
                ):
                    # Owner Q2: while the exit sell is not yet terminal (for
                    # example done_for_day) or the restore failed, the shares have
                    # no stop: say so, so health pages unprotected_position.
                    closed_codes = (*closed_codes, "UNPROTECTED_POSITION")
                all_stable = False
                statuses.append(ExitApplicationStatus.BLOCKED.value)
                codes.extend(closed_codes)
            else:
                # No lifecycle mutation or dispatch can be derived from broker-only
                # facts. Dynamic exits resume with fresh market evidence at open.
                statuses.append(ExitApplicationStatus.APPLIED.value)
                stable_plans.add(work.plan.decision_hash)
            continue
        if not _exit_facts_are_current(work, facts, now):
            all_stable = False
            statuses.append(ExitApplicationStatus.BLOCKED.value)
            codes.append("EXIT_FACTS_INCOMPLETE_OR_STALE")
            continue
        observation_now = facts.observation.observed_at
        observation_codes = application.record_broker_observations(
            broker_snapshot=facts.broker_snapshot,
            observed_at=facts.observation.broker_observed_at,
        )
        if observation_codes:
            all_stable = False
            statuses.append(ExitApplicationStatus.BLOCKED.value)
            codes.extend(observation_codes)
            continue
        if initial_protection_pending(work.exit, work.plan, facts.observation):
            all_stable = False
            statuses.append(ExitApplicationStatus.BLOCKED.value)
            codes.append("INITIAL_PROTECTION_PENDING")
            continue
        if work.exit.phase is PaperExitPhase.QUARANTINED and not initial_protection_quarantine(
            work.exit, work.plan
        ):
            all_stable = False
            statuses.append(ExitApplicationStatus.QUARANTINED.value)
            codes.append("EXISTING_EXIT_QUARANTINED")
            continue

        actionable_chain = any(
            item.should_dispatch or item.requires_lookup for item in work.dispatches
        )
        if work.dispatches:
            recovered = application.recover(
                plan=work.plan,
                previous_exit=work.previous_exit,
                transition=work.transition,
                dispatches=work.dispatches,
                broker_snapshot=facts.broker_snapshot,
                gates=gates,
                now=observation_now,
            )
            broker_may_have_changed()
            broker_calls += recovered.broker_calls
            if recovered.status is not ExitApplicationStatus.APPLIED:
                all_stable = False
                states[-1] = recovered.exit.phase.value
                statuses.append(recovered.status.value)
                codes.extend(recovered.discrepancy_codes)
                continue
            if actionable_chain:
                all_stable = False
                statuses.append(recovered.status.value)
                codes.append("EXISTING_EXIT_ACTION_CHAIN_ADVANCED")
                continue

        if full_exit_protection_restore_required(work.exit, work.plan, facts.observation):
            # PS-104: the full-exit sell ended with shares left and no stop.
            # Restore the released stop for the remaining shares (journal-first,
            # once per command); if that fails nothing is sent and the position
            # is reported unprotected, which pages.
            restored = application.restore_after_terminal_full_exit(
                plan=work.plan, exit=work.exit, gates=gates,
            )
            broker_may_have_changed()
            broker_calls += restored.broker_calls
            all_stable = False
            states[-1] = restored.exit.phase.value
            statuses.append(restored.status.value)
            codes.extend(restored.discrepancy_codes)
            if (
                restored.status is not ExitApplicationStatus.APPLIED
                or restored.exit.phase is not PaperExitPhase.PROTECTION_RESTORE_PENDING
            ):
                codes.append("UNPROTECTED_POSITION")
            continue

        if first_reduction_protection_restore_required(work.exit, work.plan, facts.observation):
            # W-42 (B): the reduction's half-sell ended with shares its residual
            # stop does not cover. Restore the released stop for exactly those
            # shares (journal-first, once per command); a failure pages.
            restored = application.restore_after_terminal_exit_sell(
                plan=work.plan, exit=work.exit, gates=gates,
            )
            broker_may_have_changed()
            broker_calls += restored.broker_calls
            all_stable = False
            states[-1] = restored.exit.phase.value
            statuses.append(restored.status.value)
            codes.extend(restored.discrepancy_codes)
            if (
                restored.status is not ExitApplicationStatus.APPLIED
                or restored.exit.phase is not PaperExitPhase.PROTECTION_RESTORE_PENDING
            ):
                codes.append("UNPROTECTED_POSITION")
            continue

        transition = apply_exit_observation(work.exit, work.plan, facts.observation)
        if (
            initial_protection_quarantine(work.exit, work.plan)
            and transition.exit.phase is PaperExitPhase.QUARANTINED
        ):
            # A recoverable legacy quarantine remains inert until fresh facts
            # confirm protection. Do not append duplicate quarantine events.
            all_stable = False
            states[-1] = transition.exit.phase.value
            statuses.append(ExitApplicationStatus.QUARANTINED.value)
            codes.extend(transition.exit.discrepancy_codes)
            continue
        applied = application.apply(
            plan=work.plan,
            previous_exit=work.exit,
            transition=transition,
            broker_snapshot=facts.broker_snapshot,
            gates=gates,
            now=observation_now,
        )
        if applied.broker_calls or transition.commands:
            broker_may_have_changed()
        broker_calls += applied.broker_calls
        states[-1] = applied.exit.phase.value
        statuses.append(applied.status.value)
        if (
            clean_placeholder
            and _clean_entry_placeholder(applied.exit, work.plan)
            and applied.status is ExitApplicationStatus.APPLIED
            and not applied.discrepancy_codes
            and not applied.broker_calls
        ):
            clean_placeholders.add(work.plan.decision_hash)
        evidence = facts.observation.action_evidence
        if (
            evidence is not None
            and not evidence.trade_current(clock())
            and _exit_application_is_stable(applied)
        ):
            # Broker/runner work is not full trade-dependent entry evidence.
            statuses[-1] = "DATA_LIMITED"
            data_limited_symbols.append(work.plan.symbol)
            all_stable = False
            codes.append("PROTECTED_DATA_LIMITED")
            if (
                isinstance(facts, PaperExitMarketEvidenceFacts)
                and not applied.broker_calls
                and not transition.commands
            ):
                reporting_proof = protection_observation(
                    work,
                    facts,
                    limited=True,
                    expected_exit=applied.exit,
                )
                if reporting_proof is not None:
                    protection_observations.append(reporting_proof)
        elif _exit_application_is_stable(applied):
            stable_plans.add(work.plan.decision_hash)
            if (
                isinstance(facts, PaperExitMarketEvidenceFacts)
                and not applied.broker_calls
                and not transition.commands
            ):
                reporting_proof = protection_observation(
                    work,
                    facts,
                    limited=False,
                    expected_exit=applied.exit,
                )
                if reporting_proof is not None:
                    protection_observations.append(reporting_proof)
            else:
                diagnostics.reporting_rejection("PROOF_FULL_UNAVAILABLE", work.plan.symbol)
        else:
            all_stable = False
            codes.extend(applied.discrepancy_codes)
            if (
                not applied.discrepancy_codes
                and applied.status is ExitApplicationStatus.APPLIED
                and (
                    (
                        applied.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
                        and full_exit_sell_covers_position(applied.exit, facts.observation)
                    )
                    or (
                        applied.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
                        and first_reduction_sell_covers_unprotected(
                            applied.exit, facts.observation
                        )
                    )
                )
            ):
                # PS-104 / W-42 (A): the journaled full-exit or reduction sell is
                # working inside its window; those shares are exiting, not unprotected.
                codes.append(EXIT_IN_PROGRESS)
            elif not applied.discrepancy_codes:
                codes.append("EXISTING_EXIT_REQUIRES_ATTENTION")

    assessment = None
    if (
        all_stable
        and degraded_observed_at
        and max(degraded_observed_at) < min(entry_deadlines)
        and set(codes) == {"PROTECTED_EXIT_TRADE_STALE"}
    ):
        assessment = ProtectedExitAssessmentReport(
            observed_at=max(degraded_observed_at).astimezone(UTC).isoformat(),
            valid_until=min(entry_deadlines).astimezone(UTC).isoformat(),
            symbols=tuple(degraded_symbols),
        )
    return PaperExitSupervisorResult(
        recovered_exits=len(batch.work_items),
        stable=all_stable,
        entry_valid_until=min(entry_deadlines) if entry_deadlines else None,
        degraded_symbols=tuple(degraded_symbols),
        data_limited_symbols=tuple(data_limited_symbols),
        protected_exit_assessment=assessment,
        required_exit_actions=tuple(required_exit_actions),
        protection_observations=tuple(protection_observations),
        unstable_plan_decision_hashes=tuple(
            work.plan.decision_hash
            for work in batch.work_items
            if work.plan.decision_hash not in stable_plans
        ),
        clean_entry_placeholder_hashes=tuple(sorted(clean_placeholders)),
        reason_codes=tuple(dict.fromkeys(codes)),
        exit_states=tuple(states),
        application_statuses=tuple(statuses),
        broker_calls=broker_calls,
        owned_plan_decision_hashes=tuple(
            work.plan.decision_hash
            for work, state in zip(batch.work_items, states, strict=True)
            if _exit_owns_execution(work, state)
        ),
    )


def _begin_exit_cycle_reads(
    observations: PaperExitObservationSource,
) -> PaperExitCycleBrokerReads | None:
    begin = getattr(observations, "begin_exit_cycle", None)
    if not callable(begin):
        return None
    reads = begin()
    return reads if callable(getattr(reads, "invalidate", None)) else None


def _clean_entry_placeholder(exit: PaperExit, plan: PaperTradePlan) -> bool:
    # Observing zero exposure advances only observation bookkeeping (time, zero
    # position, evidence format version); the same rule PS-107 abandonment uses.
    return observed_pristine_entry_placeholder(exit, plan)


def _limited_capability_report(
    runtime: PaperWorkerRuntime,
    preflight: PaperCyclePreflight,
    result: PaperExitSupervisorResult,
    *,
    clock: Callable[[], datetime],
) -> ExitCapabilityAssessment | None:
    """Require complete same-cycle coverage and a final known-state check."""
    observations = result.protection_observations
    verifier = runtime.protection_reporting_verifier
    if not observations or len(observations) != result.recovered_exits:
        diagnostics.reporting_rejection("CAPABILITY_COVERAGE_INCOMPLETE")
        return None
    if (
        verifier is None
        or result.stable
        or result.required_exit_actions
        or not set(result.reason_codes) <= {"PROTECTED_DATA_LIMITED", "PROTECTED_EXIT_TRADE_STALE"}
        or "PROTECTED_DATA_LIMITED" not in result.reason_codes
        or any(
            status not in {"APPLIED", "DEGRADED", "DATA_LIMITED"}
            for status in result.application_statuses
        )
        or len({item.report.symbol for item in observations}) != len(observations)
    ):
        diagnostics.reporting_rejection("CAPABILITY_CONTEXT_INVALID")
        return None
    try:
        checked_at = clock()
        context = verifier.reporting_context(now=checked_at)
        if not isinstance(context, ProtectionReportingContext):
            diagnostics.reporting_rejection("CAPABILITY_PREFLIGHT_INVALID")
            return None
        if not verifier.verify(
            observations,
            checkpoint_id=context.checkpoint_id,
            checkpoint_hash=context.checkpoint_hash,
            now=checked_at,
        ):
            diagnostics.reporting_rejection("CAPABILITY_VERIFIER_REJECTED")
            return None
        completed_at = clock()
        _require_aware(completed_at)
        if verifier.reporting_context(now=completed_at) != context or not timedelta(
            0
        ) <= completed_at - context.broker_observed_at <= timedelta(minutes=2):
            diagnostics.reporting_rejection("CAPABILITY_PREFLIGHT_INVALID")
            return None
        until = min(context.broker_observed_at + timedelta(minutes=2),
                    *(datetime.fromisoformat(item.report.protection_verified_at)
                      + timedelta(minutes=2) for item in observations),
                    *(item.monitoring_deadline for item in observations))
        if until == context.broker_observed_at + timedelta(minutes=2):
            diagnostics.capability_deadline(
                "PORTFOLIO", "BOUND_CHECKPOINT_AGE", until, completed_at,
            )
        for item in observations:
            broker_expiry = datetime.fromisoformat(item.report.protection_verified_at)
            if until == broker_expiry + timedelta(minutes=2):
                diagnostics.capability_deadline(
                    item.report.symbol, "BOUND_BROKER_AGE", until, completed_at,
                )
            if until == item.monitoring_deadline:
                for source in item.deadline_sources:
                    diagnostics.capability_deadline(item.report.symbol, source, until, completed_at)
        if completed_at < checked_at or any(
            not timedelta(0)
            <= completed_at - datetime.fromisoformat(item.report.protection_verified_at)
            <= timedelta(minutes=2)
            or completed_at >= item.monitoring_deadline
            for item in observations
        ):
            diagnostics.reporting_rejection("CAPABILITY_EXPIRED")
            return None
        return ExitCapabilityAssessment(
            classification_as_of=completed_at.astimezone(UTC).isoformat(),
            reporting_valid_until=until.astimezone(UTC).isoformat(),
            exposure_symbols=tuple(item.report.symbol for item in observations),
            holdings=tuple(item.report for item in observations),
        )
    except Exception:
        # Reporting failure cannot authorize a trade or hide the blocked cycle.
        diagnostics.reporting_rejection("CAPABILITY_EXCEPTION")
        return None


def _degraded_exit_assessment(
    work: PaperExitRecoveryWork,
    facts: PaperExitDegradedFacts,
    now: datetime,
) -> tuple[datetime | None, tuple[str, ...]]:
    with diagnostics.collection(work.plan.symbol):
        diagnostics.stage("degraded_exit")
        result = _degraded_exit_assessment_impl(work, facts, now)
        diagnostics.degraded_metrics(facts, last_full_trade_observation(work.exit))
        diagnostics.event("DEGRADATION_REJECTED" if result[1] else "DEGRADATION_ACCEPTED")
    return result


def _degraded_exit_assessment_impl(
    work: PaperExitRecoveryWork,
    facts: PaperExitDegradedFacts,
    now: datetime,
) -> tuple[datetime | None, tuple[str, ...]]:
    """PS-069: bounded Paper-only exception; no stale-price exit authority."""
    o, snapshot, exit, plan = facts.observation, facts.broker_snapshot, work.exit, work.plan
    last_full = last_full_trade_observation(exit)
    invalid = (None, ("PROTECTED_EXIT_DEGRADATION_INVALID",))
    trailing_v2 = plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY
    # Preserve every ordinary observation invariant except the two explicit
    # stale-market flags. Future/invalid trades are rejected separately below.
    if set(_observation_codes(exit, plan, o)) != {"MARKET_SNAPSHOT_STALE", "LAST_TRADE_STALE"}:
        diagnostics.event("DEGRADATION_OBSERVATION_INVALID")
        return invalid
    if (
        exit.last_observed_at is None
        or last_full is None
        or not o.entry_fills
        or o.last_trade_at is None
        or o.last_trade is None
    ):
        diagnostics.event("DEGRADATION_STATE_INVALID")
        return invalid
    actual, risk, target = _entry_metrics(plan, o.entry_fills)
    quantity = sum(fill.quantity for fill in o.entry_fills)
    canonical = replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.INITIAL_PROTECTION,
        frozen_entry_fills=o.entry_fills,
        frozen_entry_quantity=quantity,
        frozen_entry_notional=sum((f.price * f.quantity for f in o.entry_fills), Decimal(0)),
        actual_entry=actual,
        initial_risk=risk,
        first_target=target,
        previous_confirmed_stop=plan.initial_stop,
        last_broker_position_quantity=quantity,
        last_observed_at=exit.last_observed_at,
        observation_evidence_version=exit.observation_evidence_version,
        last_full_trade_observed_at=exit.last_full_trade_observed_at,
        restored_actions=exit.restored_actions,
    )
    if (
        plan.portfolio != "CHAMPION_PAPER"
        or exit != canonical
        or target is None
        or quantity != plan.quantity
        or o.entry_intent_status is not EntryIntentStatus.FILLED
        or work.transition.commands
        or work.transition.discrepancy_codes
        or work.dispatches
        or o.entry_fills != exit.frozen_entry_fills
        or o.emergency_exit_required
        or o.mandatory_event_exit_due
        # Legacy plans keep the fixed day-10 check unchanged; a v2 plan's only
        # time obligation is its own day-60 cap (W-04).
        or (_time_exit_due(o, plan, exit) if trailing_v2 else _time_exit_due(o))
        or o.protective_triggered_or_filled
        or not o.regular_session_open
        or o.confirmed_stop != plan.initial_stop
        or o.confirmed_protective_quantity != quantity
        or snapshot.position_quantity != quantity
        or snapshot.aggregate_open_sell_quantity != quantity
        or snapshot.available_long_quantity != 0
        or o.first_reduction_filled_quantity
        or o.first_reduction_client_order_id is not None
        or o.runner_stop_client_order_id is not None
        or o.full_exit_client_order_id is not None
    ):
        diagnostics.event("DEGRADATION_STATE_INVALID")
        return invalid
    # This branch does not enter the exit application, so independently repeat
    # the concrete broker proof rather than trusting observation summary flags.
    from swing_trading_assistant.brokers import PaperOrderSide
    from swing_trading_assistant.paper_exit_observation import (
        _valid_entry_order,
        _validated_order_fills,
    )

    snapshot_codes = _initial_protection_recovery_codes(plan, work.transition, snapshot)
    if snapshot_codes:
        diagnostics.event("DEGRADATION_BROKER_INVALID")
        return None, tuple(snapshot_codes)
    entry = snapshot.entry_order
    if (
        entry is None
        or not _valid_entry_order(plan, entry)
        or entry.status != "filled"
        or entry not in snapshot.recent_orders
        or any(stop not in snapshot.recent_orders for stop in snapshot.protective_orders)
        or any(fill.broker_order_id != entry.broker_order_id for fill in snapshot.recent_fills)
        or _validated_order_fills(
            entry,
            list(snapshot.recent_fills),
            expected_side=PaperOrderSide.BUY,
        )
        is None
        or work.previous_exit.setup_key != exit.setup_key
        or work.previous_exit.plan_decision_hash != exit.plan_decision_hash
        or work.previous_exit.entry_client_order_id != exit.entry_client_order_id
        or work.previous_exit.symbol != exit.symbol
        or work.previous_exit.discrepancy_codes
        or work.previous_exit.phase
        not in {
            PaperExitPhase.AWAITING_ENTRY_TERMINAL,
            PaperExitPhase.INITIAL_PROTECTION,
        }
        or (
            work.previous_exit.frozen_entry_fills
            and work.previous_exit.frozen_entry_fills != exit.frozen_entry_fills
        )
        or (
            work.previous_exit.last_observed_at is not None
            and work.previous_exit.last_observed_at > exit.last_observed_at
        )
    ):
        diagnostics.event("DEGRADATION_BROKER_INVALID")
        return invalid
    timestamps = (
        facts.quote_at,
        facts.facts_started_at,
        facts.events_valid_until,
        facts.session_close_at,
        last_full,
    )
    if any(t.tzinfo is None or t.utcoffset() is None for t in timestamps):
        diagnostics.event("DEGRADATION_TIME_INVALID")
        return invalid
    if (
        not now <= facts.facts_started_at <= o.observed_at
        or not timedelta(0) <= o.observed_at - facts.facts_started_at <= MAX_EXIT_FACT_AGE
        or not timedelta(0) <= o.observed_at - facts.quote_at <= MAX_EXIT_FACT_AGE
        or not MAX_EXIT_FACT_AGE < o.observed_at - o.last_trade_at <= timedelta(seconds=60)
        or not timedelta(0) < o.observed_at - last_full <= timedelta(seconds=60)
        or not all(p.is_finite() and p > 0 for p in (facts.bid, facts.ask))
        or not plan.initial_stop < facts.bid < facts.ask < target
        or not plan.initial_stop < o.last_trade < target
        or (facts.ask - facts.bid) / ((facts.ask + facts.bid) / 2) > Decimal("0.0025")
    ):
        diagnostics.event("DEGRADATION_BOUNDARY_INVALID")
        return invalid
    # Day ten's mandatory exit starts at15:45 NY, even if the exchange closes later.
    from zoneinfo import ZoneInfo

    local = o.observed_at.astimezone(ZoneInfo("America/New_York"))
    time_boundary = local.replace(hour=15, minute=45, second=0, microsecond=0)
    cutoff_day = 10
    if trailing_v2:
        # v2's hard exit is day 60, 15:45 ET or 15 minutes before an early close.
        cutoff_day = TRAILING_V2_MAX_SESSIONS
        time_boundary = min(time_boundary, facts.session_close_at - timedelta(minutes=15))
    deadline = min(
        facts.quote_at + MAX_EXIT_FACT_AGE,
        facts.facts_started_at + MAX_EXIT_FACT_AGE,
        o.last_trade_at + timedelta(seconds=60),
        last_full + timedelta(seconds=60),
        facts.events_valid_until,
        facts.session_close_at,
        time_boundary if o.holding_day == cutoff_day else facts.session_close_at,
    )
    if deadline <= o.observed_at:
        diagnostics.event("DEGRADATION_EXPIRED")
        return None, ("PROTECTED_EXIT_DEGRADATION_EXPIRED",)
    return deadline, ()


def _closed_work_unchanged(
    work: PaperExitRecoveryWork,
    recovery: PaperExitRecoverySource,
    clock: Callable[[], datetime],
) -> bool:
    current_lookup = getattr(recovery, "current_exit_work", None)
    if callable(current_lookup):
        return bool(
            current_lookup(
                decision_hash=work.plan.decision_hash,
                now=clock(),
            )
            == work
        )
    current = recovery.recoverable_exit_work(now=clock())
    matches = tuple(
        item
        for item in current.work_items
        if item.plan.decision_hash == work.plan.decision_hash
    )
    return len(matches) == 1 and matches[0] == work


def _closed_local_assessment(
    work: PaperExitRecoveryWork,
    facts: PaperExitClosedSessionFacts,
    recovery: PaperExitRecoverySource,
    observations: PaperExitObservationSource,
    clock: Callable[[], datetime],
) -> tuple[str, ...]:
    # Recovery and emergency state can change while provider facts are collected.
    unchanged = _closed_work_unchanged(work, recovery, clock)
    recheck = getattr(observations, "closed_emergency_clear", None)
    emergency_clear = callable(recheck) and recheck(plan=work.plan, now=clock()) is True
    closed_codes = _closed_exit_assessment_codes(work, facts, clock())
    if not unchanged or not emergency_clear:
        with diagnostics.collection(work.plan.symbol):
            diagnostics.stage("closed_pre_journal")
            diagnostics.event(
                "CLOSED_LOCAL_STATE_CHANGED"
                if not unchanged
                else "CLOSED_EMERGENCY_RECHECK_FAILED"
            )
        closed_codes = ("CLOSED_SESSION_LOCAL_STATE_CHANGED",)
    return closed_codes


def _closed_restore_inputs_current(
    work: PaperExitRecoveryWork,
    facts: PaperExitClosedSessionFacts,
    recovery: PaperExitRecoverySource,
    clock: Callable[[], datetime],
) -> bool:
    """PS-108: fresh, well-formed closed facts for the unchanged journaled exit.

    The emergency flag is deliberately not consulted: a protective stop never
    adds risk (owner Q4). The application re-reads the broker before sending.
    """
    return bool(
        _closed_work_unchanged(work, recovery, clock)
        and _closed_exit_assessment_codes(work, facts, clock())
        != ("CLOSED_SESSION_FACTS_INVALID",)
    )


def _order_whole(value: object, *, allow_zero: bool = False) -> int | None:
    if not isinstance(value, Decimal) or not value.is_finite() or value != value.to_integral():
        return None
    result = int(value)
    return result if result > 0 or (allow_zero and result == 0) else None


def _sell_order_working(status: str) -> bool:
    try:
        status_class = classify_order_status(status)
    except ValueError:
        return True  # Unknown: never treated as ended.
    return status_class not in {
        AlpacaOrderStatusClass.FILLED,
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }


def closed_exit_sell_protection_restore_required(
    work: PaperExitRecoveryWork, facts: PaperExitClosedSessionFacts
) -> bool:
    """W-42 (C) / PS-108: a closed snapshot shows this exit's own sell ended with shares.

    Built from the closed broker snapshot only. Every condition must hold:
    a full exit or FIRST_REDUCTION is pending with no discrepancy and no
    actionable dispatch; exactly one broker order carries the pending command's
    client ID, is this exit's MARKET DAY sell of the journaled quantity, and is
    canceled, expired or rejected with part of it unfilled (``done_for_day`` or
    any working status never qualifies, owner Q2); no market sell works; every
    open stop is at the last confirmed price; the shares no stop covers are free
    (available > 0, available + open sells == position); the entry fills are
    unchanged. The restore itself re-reads and re-verifies the broker.
    """
    exit = work.exit
    snapshot = facts.broker_snapshot
    stop = exit.previous_confirmed_stop
    if (
        exit.phase not in _EXIT_SELL_PHASES
        or exit.discrepancy_codes
        or exit.pending_command_id is None
        or stop is None
        or not exit.frozen_entry_fills
        or facts.entry_fills != exit.frozen_entry_fills
        or any(
            item.should_dispatch or item.requires_lookup or item.compensation_required
            for item in work.dispatches
        )
        or not snapshot.complete
        or snapshot.regular_session_open is not False
    ):
        return False
    own = [o for o in snapshot.recent_orders if o.client_order_id == exit.pending_command_id]
    if len(own) != 1:
        return False
    sell = own[0]
    quantity = _order_whole(sell.quantity)
    filled = _order_whole(sell.filled_quantity, allow_zero=True)
    if (
        quantity is None
        or filled is None
        or sell.symbol != work.plan.symbol
        or sell.side is not PaperOrderSide.SELL
        or sell.order_type != "market"
        or sell.time_in_force != "day"
        or sell.status.strip().lower() not in _CLOSED_RESTORE_SELL_STATUSES
        or not 0 <= filled < quantity
        or sell in snapshot.protective_orders
    ):
        return False
    if any(
        o.side is PaperOrderSide.SELL and o.order_type == "market" and _sell_order_working(o.status)
        for o in snapshot.recent_orders
    ):
        return False
    if any(o.stop_price != stop for o in snapshot.protective_orders):
        return False
    position = snapshot.position_quantity
    available = snapshot.available_long_quantity
    open_sells = snapshot.aggregate_open_sell_quantity
    protective = facts.confirmed_protective_quantity
    if (
        any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (position, available, open_sells, protective)
        )
        or available <= 0
        or available + open_sells != position
        or open_sells != protective
    ):
        return False
    if exit.phase is PaperExitPhase.FULL_EXIT_PENDING:
        return bool(
            quantity == exit.pending_full_exit_quantity
            and protective == 0
            and facts.confirmed_stop is None
            and position == quantity - filled
        )
    reduction = exit.first_reduction_quantity
    return bool(
        reduction is not None
        and quantity == reduction
        and protective > 0
        and facts.confirmed_stop == stop
        and position == exit.frozen_entry_quantity - filled
        and available == reduction - filled
    )


def _closed_position_uncovered(
    work: PaperExitRecoveryWork, facts: PaperExitClosedSessionFacts
) -> bool:
    """Owner Q2: an exit-sell or restore phase whose position no stop fully covers."""
    snapshot = facts.broker_snapshot
    return bool(
        work.exit.phase in {*_EXIT_SELL_PHASES, PaperExitPhase.PROTECTION_RESTORE_PENDING}
        and isinstance(snapshot.position_quantity, int)
        and snapshot.position_quantity > 0
        and (
            facts.confirmed_stop is None
            or facts.confirmed_protective_quantity < snapshot.position_quantity
        )
    )


def _closed_restored_stop_codes(
    work: PaperExitRecoveryWork, facts: PaperExitClosedSessionFacts
) -> tuple[str, ...] | None:
    """W-42 (D): a restore stop already working over exactly the position, while closed.

    The journaled restore stop (client ID = the pending command) works at the
    restored price, it and any residual stop at that price cover exactly the
    unchanged position and nothing is free. A warning, not a quarantine page
    (owner Q3): a protected partial mandatory exit adds
    MANDATORY_PARTIAL_REVIEW_REQUIRED. Confirmation stays at the open.
    """
    exit = work.exit
    snapshot = facts.broker_snapshot
    context = exit.restore_context
    if (
        exit.phase is not PaperExitPhase.PROTECTION_RESTORE_PENDING
        or exit.discrepancy_codes
        or exit.pending_command_id is None
        or exit.pending_runner_stop is None
        or context is None
        or facts.emergency_exit_required
        or any(item.should_dispatch or item.requires_lookup for item in work.dispatches)
        or facts.entry_fills != exit.frozen_entry_fills
    ):
        return None
    restore_orders = [
        o for o in snapshot.protective_orders if o.client_order_id == exit.pending_command_id
    ]
    position = snapshot.position_quantity
    if (
        len(restore_orders) != 1
        or restore_orders[0].stop_price != exit.pending_runner_stop
        or _sell_order_working(restore_orders[0].status) is False
        or not isinstance(position, int)
        or position <= 0
        or position != exit.last_broker_position_quantity
        or snapshot.available_long_quantity != 0
        or snapshot.aggregate_open_sell_quantity != position
        or facts.confirmed_protective_quantity != position
        or facts.confirmed_stop != exit.pending_runner_stop
    ):
        return None
    partial_mandatory = (
        context.original_kind
        in {
            PaperExitCommandKind.TIME_EXIT.value,
            PaperExitCommandKind.EVENT_EXIT.value,
            PaperExitCommandKind.EMERGENCY_EXIT.value,
        }
        and position < context.total_quantity
    )
    return (
        (CLOSED_SESSION_RESTORED_STOP_WORKING, MANDATORY_PARTIAL_REVIEW_REQUIRED)
        if partial_mandatory
        else (CLOSED_SESSION_RESTORED_STOP_WORKING,)
    )


def _closed_refresh_due(
    facts: PaperExitClosedSessionFacts, *, now: datetime, monotonic_now: float,
) -> bool:
    """Retry only a well-formed collection that expired before journaling.

    This selects a read-only retry, never authorizes use of the expired proof.
    Collection, local state, protection and post-journal checks run on the new proof.
    """
    start = facts.collection_started_at
    mono_start = facts.collection_started_monotonic
    mono_end = facts.collection_completed_monotonic
    completed = facts.broker_snapshot.observed_at
    if start is None or mono_start is None or mono_end is None:
        return False
    if any(t.tzinfo is None or t.utcoffset() is None
           for t in (start, completed, now, facts.clock_observed_at, facts.next_open)):
        return False
    if not all(math.isfinite(t) for t in (mono_start, mono_end, monotonic_now)):
        return False
    wall_collection = (completed - start).total_seconds()
    mono_collection = mono_end - mono_start
    wall_age = (now - start).total_seconds()
    mono_age = monotonic_now - mono_start
    limit = MAX_EXIT_FACT_AGE.total_seconds()
    return (
        start <= completed <= now < facts.next_open
        and 0 <= wall_collection < limit
        and 0 <= mono_collection < limit
        and abs(wall_collection - mono_collection) <= 0.1
        and abs(wall_age - mono_age) <= 0.1
        and 0 <= (completed - facts.clock_observed_at).total_seconds() < limit
        and wall_age >= limit and mono_age >= limit
    )


def _closed_exit_assessment_codes(
    work: PaperExitRecoveryWork,
    facts: PaperExitClosedSessionFacts,
    now: datetime,
    *,
    stage: str = "closed_pre_journal",
) -> tuple[str, ...]:
    with diagnostics.collection(work.plan.symbol):
        diagnostics.stage(stage)
        return _closed_exit_assessment_codes_with_diagnostics(work, facts, now)


def _closed_exit_assessment_codes_with_diagnostics(
    work: PaperExitRecoveryWork,
    facts: PaperExitClosedSessionFacts,
    now: datetime,
) -> tuple[str, ...]:
    snapshot = facts.broker_snapshot
    if not facts.timing_is_current(now=now, monotonic_now=time.monotonic()):
        return ("CLOSED_SESSION_FACTS_INVALID",)
    checks = (
        (facts.setup_key == work.plan.setup_key, "CLOSED_SETUP_MISMATCH"),
        (facts.plan_decision_hash == work.plan.decision_hash, "CLOSED_PLAN_MISMATCH"),
        (facts.entry_client_order_id == work.exit.entry_client_order_id, "CLOSED_ENTRY_MISMATCH"),
        (snapshot.symbol == work.plan.symbol, "CLOSED_SYMBOL_MISMATCH"),
        (snapshot.complete, "CLOSED_SNAPSHOT_INCOMPLETE"),
        (not snapshot.regular_session_open, "CLOSED_SESSION_REOPENED"),
        (
            timedelta(0) <= snapshot.observed_at - facts.clock_observed_at <= MAX_EXIT_FACT_AGE,
            "CLOSED_SNAPSHOT_CLOCK_INVALID",
        ),
        (facts.next_open > snapshot.observed_at, "CLOSED_NEXT_OPEN_INVALID"),
        (
            work.exit.last_observed_at is None or snapshot.observed_at > work.exit.last_observed_at,
            "CLOSED_OBSERVATION_NOT_NEW",
        ),
    )
    for passed, reason in checks:
        if not passed:
            diagnostics.event(reason)
            return ("CLOSED_SESSION_FACTS_INVALID",)
    restored = _closed_restored_stop_codes(work, facts)
    if restored is not None:
        return restored
    if (
        work.exit.phase not in {PaperExitPhase.INITIAL_PROTECTION, PaperExitPhase.RUNNER}
        or work.exit.discrepancy_codes
        or work.exit.pending_command_id is not None
        or any(item.should_dispatch or item.requires_lookup for item in work.dispatches)
        or facts.emergency_exit_required
    ):
        return ("CLOSED_SESSION_EXIT_REQUIRES_ATTENTION",)
    expected_quantity = work.exit.frozen_entry_quantity - work.exit.first_reduction_filled_quantity
    expected_stop = work.exit.previous_confirmed_stop or work.plan.initial_stop
    if (
        facts.entry_fills != work.exit.frozen_entry_fills
        or expected_quantity <= 0
        or snapshot.position_quantity != expected_quantity
        or facts.confirmed_protective_quantity != expected_quantity
        or snapshot.aggregate_open_sell_quantity != expected_quantity
        or snapshot.available_long_quantity != 0
        or facts.confirmed_stop != expected_stop
    ):
        return ("CLOSED_SESSION_PROTECTION_MISMATCH",)
    return ()


def _exit_facts_are_current(
    work: PaperExitRecoveryWork,
    facts: PaperExitCycleFacts,
    now: datetime,
) -> bool:
    observation = facts.observation
    snapshot = facts.broker_snapshot
    if (
        observation.setup_key != work.plan.setup_key
        or observation.plan_decision_hash != work.plan.decision_hash
        or observation.symbol != work.plan.symbol
        or observation.entry_client_order_id != work.exit.entry_client_order_id
        or not observation.broker_snapshot_complete
        or not observation.event_snapshot_current
        or not observation.market_snapshot_current
        or not snapshot.complete
    ):
        return False
    receive_delay = observation.observed_at - now
    if not timedelta(0) <= receive_delay <= MAX_PREFLIGHT_AGE:
        return False
    for observed_at in (
        observation.broker_observed_at,
        snapshot.observed_at,
    ):
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            return False
        age = observation.observed_at - observed_at
        if not timedelta(0) <= age <= MAX_EXIT_FACT_AGE:
            return False
    if observation.action_evidence is not None:
        evidence = observation.action_evidence
        return bool(
            evidence.plan_decision_hash == work.plan.decision_hash
            and evidence.symbol == work.plan.symbol
            and not evidence.validation_codes(observation.observed_at)
        )
    if observation.last_trade_at is None:
        return False
    return (
        observation.last_trade_at.tzinfo is not None
        and timedelta(0) <= observation.observed_at - observation.last_trade_at <= MAX_EXIT_FACT_AGE
    )


def _exit_application_is_stable(result: PaperExitApplicationResult) -> bool:
    return bool(
        result.status is ExitApplicationStatus.APPLIED
        and not result.discrepancy_codes
        and result.exit.phase
        in {
            PaperExitPhase.INITIAL_PROTECTION,
            PaperExitPhase.RUNNER,
            PaperExitPhase.CLOSED,
        }
    )


def _exit_owns_execution(work: PaperExitRecoveryWork, state: str) -> bool:
    if state in {
        PaperExitPhase.INITIAL_PROTECTION.value,
        PaperExitPhase.FIRST_REDUCTION_PENDING.value,
        PaperExitPhase.RUNNER.value,
        PaperExitPhase.RUNNER_STOP_PENDING.value,
        PaperExitPhase.FULL_EXIT_PENDING.value,
        PaperExitPhase.PROTECTIVE_EXIT_PENDING.value,
        PaperExitPhase.CLOSED.value,
    }:
        return True
    return bool(
        state == PaperExitPhase.QUARANTINED.value
        and work.exit.frozen_entry_quantity > 0
        and work.exit.previous_confirmed_stop is not None
    )


def _with_exit_result(
    report: WorkerCycleReport, result: PaperExitSupervisorResult
) -> WorkerCycleReport:
    return replace(
        report,
        recovered_exits=result.recovered_exits,
        exit_states=result.exit_states,
        exit_application_statuses=result.application_statuses,
        exit_broker_calls=result.broker_calls,
        degraded_exit_symbols=result.degraded_symbols,
        data_limited_exit_symbols=result.data_limited_symbols,
        protected_exit_assessment=result.protected_exit_assessment,
        required_exit_actions=result.required_exit_actions,
        reason_codes=tuple(dict.fromkeys((*report.reason_codes, *result.reason_codes))),
    )


def _execution_gates(settings: Settings, preflight: PaperCyclePreflight) -> PaperExecutionGates:
    return PaperExecutionGates(
        provider_connectivity_enabled=settings.provider_connectivity_enabled,
        paper_order_submission_enabled=settings.paper_order_submission_enabled,
        live_execution_enabled=settings.live_execution_enabled,
        data_eligible=preflight.data_eligible,
        event_eligible=preflight.event_eligible,
        research_eligible=preflight.research_eligible,
        cash_eligible=preflight.account_complete
        and preflight.account_eligible
        and preflight.cash_eligible,
        exposure_eligible=preflight.exposure_eligible,
        broker_policy_eligible=preflight.account_complete
        and preflight.account_eligible
        and preflight.broker_policy_eligible,
        reconciliation_clean=preflight.reconciliation_complete
        and preflight.reconciliation_clear
        and preflight.bootstrap_clear,
        kill_switch_engaged=preflight.kill_switch_engaged,
    )


def _recovery_is_stable(result: PaperExecutionWorkflowResult) -> bool:
    return result.reconciliation.clean and result.execution.state not in {
        PaperExecutionState.SUBMISSION_UNCERTAIN,
        PaperExecutionState.QUARANTINED,
    }


def _execution_is_fully_protected(execution: PaperExecution) -> bool:
    return bool(
        execution.filled_quantity > 0
        and execution.protected_quantity == execution.filled_quantity
        and execution.state in {PaperExecutionState.FILLED, PaperExecutionState.CANCELED}
    )


def _account_allows_plan(account: AlpacaPaperAccount, plan: PaperTradePlan) -> bool:
    return not paper_account_policy_reason_codes(
        account,
        required_notional=plan.maximum_notional,
    )


def _preflight_snapshot_fresh(preflight: PaperCyclePreflight, now: datetime) -> bool:
    observed_at = preflight.broker_observed_at
    if observed_at is None or not preflight.checkpoint_id:
        return False
    _require_aware(observed_at)
    age = now - observed_at
    return timedelta(0) <= age <= MAX_PREFLIGHT_AGE


def _preflight_reason_codes(preflight: PaperCyclePreflight, now: datetime) -> tuple[str, ...]:
    if preflight.reason_codes:
        # PS-100: an explicit reason (NO_PENDING_PLAN, MARKET_SESSION_CLOSED,
        # KNOWN_*_INCOMPLETE, ...) must not hide this cycle's checkpoint mismatch
        # from health. Reporting only; the cycle is blocked either way.
        if not preflight.checkpoint_mismatch:
            return preflight.reason_codes
        return tuple(
            dict.fromkeys(
                (
                    *preflight.reason_codes,
                    *(() if preflight.reconciliation_clear else ("RECONCILIATION_NOT_CLEAR",)),
                    *(() if preflight.bootstrap_clear else ("BOOTSTRAP_NOT_CLEAR",)),
                )
            )
        )
    reasons: list[str] = []
    if not preflight.account_complete:
        reasons.append("ACCOUNT_SNAPSHOT_INCOMPLETE")
    if not preflight.account_eligible or paper_account_policy_reason_codes(preflight.account):
        reasons.append("ACCOUNT_POLICY_BLOCKED")
    if not preflight.market_session_open:
        reasons.append("MARKET_SESSION_CLOSED")
    if not preflight.reconciliation_complete:
        reasons.append("RECONCILIATION_INCOMPLETE")
    if not preflight.reconciliation_clear:
        reasons.append("RECONCILIATION_NOT_CLEAR")
    if not preflight.bootstrap_clear:
        reasons.append("BOOTSTRAP_NOT_CLEAR")
    if not _preflight_snapshot_fresh(preflight, now):
        reasons.append("PREFLIGHT_SNAPSHOT_NOT_FRESH")
    if not preflight.data_eligible:
        reasons.append("DATA_INELIGIBLE")
    if not preflight.event_eligible:
        reasons.append("EVENT_INELIGIBLE")
    if not preflight.research_eligible:
        reasons.append("RESEARCH_INELIGIBLE")
    if not preflight.cash_eligible:
        reasons.append("CASH_INELIGIBLE")
    if not preflight.exposure_eligible:
        reasons.append("EXPOSURE_INELIGIBLE")
    if not preflight.broker_policy_eligible:
        reasons.append("BROKER_POLICY_INELIGIBLE")
    if preflight.kill_switch_engaged:
        reasons.append("KILL_SWITCH_ENGAGED")
    return tuple(reasons) or ("PAPER_PREFLIGHT_NOT_CLEAR",)


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Worker cycle timestamp must be timezone-aware.")


def _report(
    mode: WorkerMode, status: WorkerCycleStatus, reason_codes: tuple[str, ...]
) -> WorkerCycleReport:
    return WorkerCycleReport(
        mode=mode.value,
        status=status.value,
        reason_codes=reason_codes,
        recovered_intents=0,
        claimed_new_intent=False,
        submission_attempted=False,
        review_states=(),
    )


def run_worker_loop(
    *,
    settings: Settings,
    factory: WorkerRuntimeFactory,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    max_cycles: int | None = None,
    quote_skip_recorder: QuoteSkipRecorder | None = None,
) -> None:
    """Run sanitized cycles; a failed cycle never widens authorization."""
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive.")
    settings = replace(settings, worker_poll_seconds=poll_seconds)
    completed = 0
    try:
        while max_cycles is None or completed < max_cycles:
            with diagnostics.cycle(emit) as context:
                stale_data.LEDGER.begin_cycle()
                cycle_now = clock()
                report = run_worker_cycle(
                    settings=settings,
                    factory=factory,
                    now=cycle_now,
                    clock=clock,
                )
                if report.mode == WorkerMode.PAPER:
                    report = _with_stale_data(report, cycle_now)
                if report.mode == WorkerMode.PAPER and report.protected_exit_assessment is not None:
                    report = _completed_protected_assessment(report, clock())
                if report.mode == WorkerMode.PAPER and report.capability_assessment is not None:
                    report = _completed_capability_assessment(report, clock())
                payload = {
                    **asdict(report),
                    "cycle_id": context.cycle_id,
                    "revision": context.revision,
                }
                emit(json.dumps(payload, sort_keys=True))
            if report.mode == WorkerMode.PAPER:
                # After the report, its assessments and the cycle diagnostics are emitted:
                # a slow or failed telemetry write can never consume their validity windows.
                _record_quote_skips(quote_skip_recorder, report, cycle_now, context.cycle_id)
            completed += 1
            if max_cycles is None or completed < max_cycles:
                sleep(poll_seconds)
    finally:
        close = getattr(factory, "close", None)
        if callable(close):
            close()


def _with_stale_data(report: WorkerCycleReport, completed_at: datetime) -> WorkerCycleReport:
    """Attach the 2-week-review counters; a stale skip is recorded, never escalated."""
    try:
        skips = stale_data.LEDGER.cycle_skips()
        counters = {**stale_data.LEDGER.snapshot(completed_at), "cycle_skips": list(skips)}
    except Exception:
        return report
    if not skips:
        return replace(report, cycle_outcome=report.status, stale_data=counters)
    return replace(
        report,
        cycle_outcome=stale_data.SKIPPED_STALE_DATA,
        reason_codes=tuple(dict.fromkeys((*report.reason_codes, stale_data.SKIPPED_STALE_DATA))),
        stale_data=counters,
    )


def _record_quote_skips(
    recorder: QuoteSkipRecorder | None, report: WorkerCycleReport, started_at: datetime,
    cycle_id: str,
) -> None:
    """Persist the finished cycle's skips (W-17); never changes the cycle or its report."""
    if recorder is None:
        return
    try:
        stale = report.stale_data or {}
        skips = stale.get("cycle_skips")
        recorder.record(
            cycle_id=cycle_id, cycle_started_at=started_at, report_status=report.status,
            skips=tuple(item for item in skips if isinstance(item, dict))
            if isinstance(skips, list | tuple) else (),
            required_exit_symbols=tuple(item.symbol for item in report.required_exit_actions),
        )
    except Exception:
        # Telemetry must never change an execution decision or fail a cycle.
        return


# Bounds connecting for the telemetry-only engine; the statement timeout bounds the write.
QUOTE_SKIP_CONNECT_TIMEOUT_SECONDS = 2


def _quote_skip_recorder(settings: Settings) -> QuoteSkipRecorder | None:
    if not settings.signal_loss_rollup_enabled:
        return None
    from swing_trading_assistant.database import build_session_factory
    from swing_trading_assistant.signal_loss import PostgresQuoteSkipRecorder

    return PostgresQuoteSkipRecorder(build_session_factory(
        settings, connect_args={"connect_timeout": QUOTE_SKIP_CONNECT_TIMEOUT_SECONDS}))


def _completed_protected_assessment(
    report: WorkerCycleReport,
    completed_at: datetime,
) -> WorkerCycleReport:
    """Refresh only report as-of time; never extend an evidence deadline.

    This runs after the execution cycle. An expired or backward completion clock
    cannot present an accepted exception as current in the emitted wire report.
    Existing reasons/statuses remain unchanged so absent proof stays fail-closed.
    """
    assessment = report.protected_exit_assessment
    if assessment is None:
        return report
    valid_clock = completed_at.tzinfo is not None and completed_at.utcoffset() is not None
    if not valid_clock or not (
        datetime.fromisoformat(assessment.observed_at)
        <= completed_at
        < datetime.fromisoformat(assessment.valid_until)
    ):
        return replace(report, protected_exit_assessment=None)
    return replace(
        report,
        protected_exit_assessment=replace(
            assessment,
            observed_at=completed_at.astimezone(UTC).isoformat(),
        ),
    )


def _completed_capability_assessment(
    report: WorkerCycleReport,
    completed_at: datetime,
) -> WorkerCycleReport:
    assessment = report.capability_assessment
    if assessment is None:
        return report
    if (
        completed_at.tzinfo is None
        or not (
            datetime.fromisoformat(assessment.classification_as_of)
            <= completed_at
            < datetime.fromisoformat(assessment.reporting_valid_until)
        )
        or any(
            not timedelta(0)
            <= completed_at - datetime.fromisoformat(item.protection_verified_at)
            <= timedelta(minutes=2)
            for item in assessment.holdings
        )
    ):
        diagnostics.reporting_rejection("CAPABILITY_EXPIRED")
        return replace(report, capability_assessment=None)
    return replace(
        report,
        capability_assessment=replace(
            assessment,
            classification_as_of=completed_at.astimezone(UTC).isoformat(),
        ),
    )


def main() -> None:
    from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory

    settings = Settings.from_env()
    run_worker_loop(
        settings=settings, factory=DefaultWorkerRuntimeFactory(),
        quote_skip_recorder=_quote_skip_recorder(settings),
    )


if __name__ == "__main__":
    # Provider adapters import the canonical module's typed facts. Running the
    # supervisor defined under __main__ would create a second, incompatible class
    # identity and reject those facts despite an identical source definition.
    from swing_trading_assistant.worker import main as worker_main

    worker_main()
