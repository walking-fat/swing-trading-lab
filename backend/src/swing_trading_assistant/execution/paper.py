"""Deterministic Paper entry orchestration without external side effects.

Functions in this module return immutable state and command values.  They never
call a broker.  A future adapter may persist a returned command in an outbox and
execute it only after the transaction commits.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.entry_window import entry_clock_open
from swing_trading_assistant.planning import CHAMPION_PORTFOLIO, PaperTradePlan
from swing_trading_assistant.stale_data import QUOTE_REFERENCE_MAX_SPREAD


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    NOT_REQUIRED = "NOT_REQUIRED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class EligibilityOutcome(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    WAIT = "WAIT"
    BLOCKED = "BLOCKED"
    CANCEL_PERMANENTLY = "CANCEL_PERMANENTLY"
    TERMINAL = "TERMINAL"


class PaperExecutionState(StrEnum):
    PUBLISHED = "PUBLISHED"
    SUBMISSION_PENDING = "SUBMISSION_PENDING"
    SUBMISSION_UNCERTAIN = "SUBMISSION_UNCERTAIN"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    KILLED = "KILLED"
    QUARANTINED = "QUARANTINED"


class BrokerOrderStatus(StrEnum):
    ACCEPTED = "ACCEPTED"
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


class CommandKind(StrEnum):
    SUBMIT_ENTRY = "SUBMIT_ENTRY"
    CANCEL_ENTRY_REMAINDER = "CANCEL_ENTRY_REMAINDER"
    ENSURE_PROTECTIVE_STOP = "ENSURE_PROTECTIVE_STOP"
    RECONCILE = "RECONCILE"


@dataclass(frozen=True, slots=True)
class ExecutionApproval:
    status: ApprovalStatus = ApprovalStatus.PENDING
    plan_decision_hash: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PaperExecutionGates:
    """Fail-closed gates. Every risk-increasing capability defaults to false."""

    provider_connectivity_enabled: bool = False
    paper_order_submission_enabled: bool = False
    live_execution_enabled: bool = False
    data_eligible: bool = False
    event_eligible: bool = False
    research_eligible: bool = False
    cash_eligible: bool = False
    exposure_eligible: bool = False
    broker_policy_eligible: bool = False
    reconciliation_clean: bool = False
    kill_switch_engaged: bool = False


@dataclass(frozen=True, slots=True)
class ActivationObservation:
    source: str
    symbol: str
    feed: str
    observed_at: datetime
    last_trade: Decimal
    bid: Decimal
    ask: Decimal
    last_trade_at: datetime
    quote_at: datetime
    regular_session_open: bool
    quote_conditions: tuple[str, ...]
    trade_conditions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EligibilityReview:
    outcome: EligibilityOutcome
    reasons: tuple[str, ...]
    gate_checks: tuple[tuple[str, bool], ...]


@dataclass(frozen=True, slots=True)
class ExecutionCommand:
    kind: CommandKind
    idempotency_key: str
    quantity: int
    maximum_limit_price: Decimal | None = None
    broker_order_id: str | None = None
    order_type: str | None = None
    time_in_force: str | None = None
    order_class: str | None = None
    protective_stop_price: Decimal | None = None
    lookup_client_order_id: str | None = None


@dataclass(frozen=True, slots=True)
class BrokerOrderObservation:
    broker_order_id: str
    client_order_id: str
    symbol: str
    side: str
    requested_quantity: int
    limit_price: Decimal
    status: BrokerOrderStatus
    cumulative_filled_quantity: int
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class PaperExecution:
    setup_key: str
    plan_decision_hash: str
    client_order_id: str
    requested_quantity: int
    state: PaperExecutionState = PaperExecutionState.PUBLISHED
    submission_requested: bool = False
    broker_order_id: str | None = None
    filled_quantity: int = 0
    protected_quantity: int = 0
    cancel_requested: bool = False
    risk_increase_frozen: bool = False
    last_broker_observed_at: datetime | None = None
    last_broker_status: BrokerOrderStatus | None = None
    discrepancy_codes: tuple[str, ...] = ()

    @property
    def remaining_quantity(self) -> int:
        return self.requested_quantity - self.filled_quantity


@dataclass(frozen=True, slots=True)
class Transition:
    execution: PaperExecution
    commands: tuple[ExecutionCommand, ...] = ()
    discrepancy_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    clean: bool
    discrepancy_codes: tuple[str, ...]
    local_filled_quantity: int
    broker_filled_quantity: int | None
    broker_position_quantity: int
    protected_quantity: int


@dataclass(frozen=True, slots=True)
class ExecutionReviewReport:
    setup_key: str
    plan_decision_hash: str
    state: str
    eligibility_outcome: str
    eligibility_reasons: tuple[str, ...]
    gate_checks: tuple[tuple[str, bool], ...]
    submission_requested: bool
    requested_quantity: int
    filled_quantity: int
    remaining_quantity: int
    protected_quantity: int
    broker_order_bound: bool
    cancel_requested: bool
    risk_increase_frozen: bool
    reconciliation_clean: bool
    discrepancy_codes: tuple[str, ...]
    safe_to_submit: bool


_TERMINAL_STATES = {
    PaperExecutionState.FILLED,
    PaperExecutionState.CANCELED,
    PaperExecutionState.REJECTED,
    PaperExecutionState.EXPIRED,
    PaperExecutionState.KILLED,
    PaperExecutionState.QUARANTINED,
}


_TERMINAL_BROKER_STATUSES = frozenset({
    BrokerOrderStatus.FILLED,
    BrokerOrderStatus.CANCELED,
    BrokerOrderStatus.EXPIRED,
    BrokerOrderStatus.REJECTED,
})


def broker_status_is_terminal(status: BrokerOrderStatus | None) -> bool:
    """True once the broker can no longer fill the entry order."""
    return status in _TERMINAL_BROKER_STATUSES


# PS-101: a quarantined entry whose broker position lost (or never got) its
# initial stop gets at most this many recovery stop attempts per episode. An
# episode is the entry's filled quantity; a different fill is a new episode.
MAX_PROTECTION_RECOVERY_ATTEMPTS = 2


def protection_recovery_idempotency_key(
    client_order_id: str, filled_quantity: int, attempt: int
) -> str:
    """Deterministic, never-reused identity of one PS-101 recovery stop attempt.

    It keeps the ``protect:{entry client id}:`` prefix of every entry-owned stop
    so journal, recovery and exit recognizers treat it as initial protection.
    """
    if not client_order_id or filled_quantity <= 0:
        raise ValueError("A recovery stop needs an entry identity and a positive fill.")
    if not 1 <= attempt <= MAX_PROTECTION_RECOVERY_ATTEMPTS:
        raise ValueError("Recovery stop attempt is outside its bound.")
    return f"protect:{client_order_id}:{filled_quantity}:ps101-{attempt}"


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")


def _stable_client_order_id(plan_decision_hash: str) -> str:
    return client_order_id_for(f"paper-entry:{plan_decision_hash}")


def new_paper_execution(plan: PaperTradePlan) -> PaperExecution:
    if plan.portfolio != CHAMPION_PORTFOLIO:
        raise ValueError("Paper execution only accepts CHAMPION_PAPER plans.")
    if plan.side != "BUY_LONG" or plan.entry_order_type != "BOUNDED_MARKETABLE_LIMIT":
        raise ValueError("Paper execution requires a bounded long entry plan.")
    if plan.state != "PUBLISHED_NO_SUBMISSION":
        raise ValueError("Paper execution only accepts an immutable published plan.")
    if plan.quantity < 2:
        raise ValueError("Paper execution requires at least two whole shares.")
    if plan.initial_stop <= 0 or plan.initial_stop >= plan.entry_trigger:
        raise ValueError("Plan stop boundary is invalid.")
    if plan.maximum_entry < plan.entry_trigger:
        raise ValueError("Plan maximum entry cannot be below its trigger.")
    _require_aware(plan.valid_from, "plan.valid_from")
    _require_aware(plan.expires_at, "plan.expires_at")
    if plan.valid_from >= plan.expires_at:
        raise ValueError("Plan activation window is empty.")
    return PaperExecution(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        client_order_id=_stable_client_order_id(plan.decision_hash),
        requested_quantity=plan.quantity,
    )


def _approval_reasons(
    plan: PaperTradePlan, approval: ExecutionApproval, now: datetime
) -> list[str]:
    if approval.status is ApprovalStatus.NOT_REQUIRED:
        return [] if plan.portfolio == CHAMPION_PORTFOLIO else ["APPROVAL_REQUIRED"]
    if approval.status is ApprovalStatus.PENDING:
        return ["APPROVAL_PENDING"]
    if approval.status is ApprovalStatus.REJECTED:
        return ["APPROVAL_REJECTED"]
    if approval.plan_decision_hash != plan.decision_hash:
        return ["APPROVAL_PLAN_HASH_MISMATCH"]
    if approval.expires_at is None:
        return ["APPROVAL_EXPIRATION_MISSING"]
    _require_aware(approval.expires_at, "approval.expires_at")
    if now > approval.expires_at:
        return ["APPROVAL_EXPIRED"]
    return []


def check_plan_eligibility(
    *,
    plan: PaperTradePlan,
    execution: PaperExecution,
    gates: PaperExecutionGates,
    approval: ExecutionApproval,
    observation: ActivationObservation | None,
    now: datetime,
) -> EligibilityReview:
    """Apply configuration, policy, window, and quote gates in stable order."""
    _require_aware(now, "now")
    if execution.setup_key != plan.setup_key or execution.plan_decision_hash != plan.decision_hash:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            ("EXECUTION_PLAN_IDENTITY_MISMATCH",),
            (),
        )
    if execution.state in _TERMINAL_STATES or execution.submission_requested:
        return EligibilityReview(EligibilityOutcome.TERMINAL, ("SUBMIT_ONCE_LOCKED",), ())

    gate_checks = (
        ("provider_connectivity_enabled", gates.provider_connectivity_enabled),
        ("paper_order_submission_enabled", gates.paper_order_submission_enabled),
        ("live_execution_disabled", not gates.live_execution_enabled),
        ("kill_switch_disengaged", not gates.kill_switch_engaged),
        ("data_eligible", gates.data_eligible),
        ("event_eligible", gates.event_eligible),
        ("research_eligible", gates.research_eligible),
        ("cash_eligible", gates.cash_eligible),
        ("exposure_eligible", gates.exposure_eligible),
        ("broker_policy_eligible", gates.broker_policy_eligible),
        ("reconciliation_clean", gates.reconciliation_clean),
    )
    hard_cancel_reasons: list[str] = []
    if gates.live_execution_enabled:
        hard_cancel_reasons.append("LIVE_EXECUTION_FORBIDDEN")
    if gates.kill_switch_engaged:
        hard_cancel_reasons.append("KILL_SWITCH_ENGAGED")
    for name, passed in gate_checks[4:]:
        if not passed:
            hard_cancel_reasons.append(f"{name.upper()}_FAILED")
    approval_reasons = _approval_reasons(plan, approval, now)
    terminal_approval_reasons = {
        "APPROVAL_REJECTED",
        "APPROVAL_EXPIRED",
        "APPROVAL_EXPIRATION_MISSING",
        "APPROVAL_PLAN_HASH_MISMATCH",
    }
    if any(reason in terminal_approval_reasons for reason in approval_reasons):
        hard_cancel_reasons.extend(approval_reasons)
    if hard_cancel_reasons:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            tuple(hard_cancel_reasons),
            gate_checks,
        )

    if now >= plan.expires_at:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY, ("PLAN_EXPIRED",), gate_checks
        )

    blocked_reasons = []
    if not gates.provider_connectivity_enabled:
        blocked_reasons.append("PROVIDER_CONNECTIVITY_DISABLED")
    if not gates.paper_order_submission_enabled:
        blocked_reasons.append("PAPER_ORDER_SUBMISSION_DISABLED")
    blocked_reasons.extend(approval_reasons)
    if blocked_reasons:
        return EligibilityReview(
            EligibilityOutcome.BLOCKED, tuple(blocked_reasons), gate_checks
        )

    if now < plan.valid_from:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("ACTIVATION_WINDOW_NOT_OPEN",), gate_checks
        )
    if observation is None:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("ACTIVATION_OBSERVATION_MISSING",), gate_checks
        )
    for value, name in (
        (observation.observed_at, "observation.observed_at"),
        (observation.last_trade_at, "observation.last_trade_at"),
        (observation.quote_at, "observation.quote_at"),
    ):
        _require_aware(value, name)
    if observation.source != "ALPACA_MARKET_DATA":
        return EligibilityReview(
            EligibilityOutcome.BLOCKED, ("UNTRUSTED_ACTIVATION_SOURCE",), gate_checks
        )
    if observation.symbol != plan.symbol:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            ("ACTIVATION_SYMBOL_MISMATCH",),
            gate_checks,
        )
    if observation.feed not in {"iex", "sip"}:
        return EligibilityReview(
            EligibilityOutcome.BLOCKED, ("DELAYED_OR_UNKNOWN_FEED",), gate_checks
        )
    conditions = (*observation.quote_conditions, *observation.trade_conditions)
    if any(not value or not value.isascii() for value in conditions):
        return EligibilityReview(
            EligibilityOutcome.BLOCKED, ("INVALID_MARKET_CONDITIONS",), gate_checks
        )
    observed_age = (now - observation.observed_at).total_seconds()
    if not 0 <= observed_age <= 5:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("STALE_OR_FUTURE_OBSERVATION",), gate_checks
        )
    if not observation.regular_session_open:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("OUTSIDE_REGULAR_SESSION",), gate_checks
        )
    # Owner decision 2: quote age <= 5s is the only order-time freshness gate.
    # A sparse (stale) last trade no longer defers entry when the quote is fresh;
    # the quote midpoint is the reference price instead. A future-dated trade
    # print remains invalid evidence.
    trade_age = (now - observation.last_trade_at).total_seconds()
    quote_age = (now - observation.quote_at).total_seconds()
    if trade_age < 0 or not 0 <= quote_age <= 5:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("STALE_OR_FUTURE_OBSERVATION",), gate_checks
        )
    if observation.bid <= 0 or observation.ask <= observation.bid:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("INVALID_OR_LOCKED_QUOTE",), gate_checks
        )
    trade_fresh = trade_age <= 5
    if trade_fresh and observation.last_trade <= 0:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("INVALID_LAST_TRADE",), gate_checks
        )
    spread = (observation.ask - observation.bid) / (
        (observation.ask + observation.bid) / Decimal(2)
    )
    if not trade_fresh and spread > QUOTE_REFERENCE_MAX_SPREAD:
        # A quote-derived reference price needs an executable-quality spread
        # before it may retire a setup or trigger an entry.
        return EligibilityReview(EligibilityOutcome.WAIT, ("SPREAD_TOO_WIDE",), gate_checks)
    reference = (
        observation.last_trade if trade_fresh
        else (observation.bid + observation.ask) / Decimal(2)
    )
    if reference > plan.maximum_entry:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            ("MAXIMUM_ENTRY_EXCEEDED",),
            gate_checks,
        )
    if reference <= plan.pullback_low or reference <= plan.initial_stop:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            ("SETUP_PRICE_FLOOR_BREACHED",),
            gate_checks,
        )
    # A wide venue quote can prohibit entry without invalidating the setup.
    # Actual trade-price breaches above remain terminal; an ask-only breach
    # requires an executable-quality spread before it can retire the plan.
    if spread > QUOTE_REFERENCE_MAX_SPREAD:
        return EligibilityReview(EligibilityOutcome.WAIT, ("SPREAD_TOO_WIDE",), gate_checks)
    if observation.ask > plan.maximum_entry:
        return EligibilityReview(
            EligibilityOutcome.CANCEL_PERMANENTLY,
            ("MAXIMUM_ENTRY_EXCEEDED",),
            gate_checks,
        )
    # Continue trustworthy pre-fill invalidation after the first activation
    # opens, including the second session's opening and the first day's tail.
    # The daily clock restricts new orders, not permanent setup monitoring.
    if not entry_clock_open(now):
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("OUTSIDE_DAILY_ENTRY_WINDOW",), gate_checks
        )
    if reference < plan.entry_trigger:
        return EligibilityReview(
            EligibilityOutcome.WAIT, ("ENTRY_TRIGGER_NOT_REACHED",), gate_checks
        )
    return EligibilityReview(EligibilityOutcome.ELIGIBLE, (), gate_checks)


def request_submission(
    execution: PaperExecution, plan: PaperTradePlan, review: EligibilityReview
) -> Transition:
    """Create the only allowed entry command and irreversibly consume submit-once."""
    if review.outcome is not EligibilityOutcome.ELIGIBLE:
        return Transition(execution)
    if execution.submission_requested or execution.state is not PaperExecutionState.PUBLISHED:
        return Transition(execution)
    command = ExecutionCommand(
        kind=CommandKind.SUBMIT_ENTRY,
        idempotency_key=f"paper-entry:{execution.plan_decision_hash}",
        quantity=execution.requested_quantity,
        maximum_limit_price=plan.maximum_entry,
        order_type="LIMIT",
        time_in_force="DAY",
    )
    return Transition(
        replace(
            execution,
            state=PaperExecutionState.SUBMISSION_PENDING,
            submission_requested=True,
        ),
        (command,),
    )


def mark_submission_uncertain(execution: PaperExecution) -> Transition:
    """Freeze risk and require lookup by client ID after an unknown submit result."""
    if execution.state is not PaperExecutionState.SUBMISSION_PENDING:
        return Transition(execution)
    command = ExecutionCommand(
        CommandKind.RECONCILE,
        f"reconcile:{execution.client_order_id}",
        execution.requested_quantity,
        lookup_client_order_id=execution.client_order_id,
    )
    return Transition(
        replace(
            execution,
            state=PaperExecutionState.SUBMISSION_UNCERTAIN,
            risk_increase_frozen=True,
        ),
        (command,),
    )


def mark_submission_rejected(execution: PaperExecution) -> Transition:
    """Record a definitive broker rejection without permitting another submission."""
    if execution.state is not PaperExecutionState.SUBMISSION_PENDING:
        return Transition(execution)
    return Transition(replace(execution, state=PaperExecutionState.REJECTED))


def quarantine_execution(execution: PaperExecution, code: str) -> Transition:
    """Fail closed on an application or reconciliation boundary mismatch."""
    if not code or not code.isascii():
        raise ValueError("A stable ASCII discrepancy code is required.")
    codes = tuple(dict.fromkeys((*execution.discrepancy_codes, code)))
    return Transition(
        replace(
            execution,
            state=PaperExecutionState.QUARANTINED,
            risk_increase_frozen=True,
            discrepancy_codes=codes,
        ),
        discrepancy_codes=(code,),
    )


def request_cancel(execution: PaperExecution, *, reason: str) -> Transition:
    """Cancel only a working remainder; filled shares remain risk-managed."""
    if (
        execution.state in _TERMINAL_STATES
        or execution.state is PaperExecutionState.CANCEL_PENDING
        or execution.cancel_requested
    ):
        return Transition(execution)
    if not execution.submission_requested:
        return Transition(replace(execution, state=PaperExecutionState.KILLED))
    if execution.broker_order_id is None:
        command = ExecutionCommand(
            CommandKind.RECONCILE,
            f"reconcile:{execution.client_order_id}",
            execution.remaining_quantity,
            lookup_client_order_id=execution.client_order_id,
        )
        return Transition(
            replace(
                execution,
                state=PaperExecutionState.SUBMISSION_UNCERTAIN,
                cancel_requested=True,
                risk_increase_frozen=True,
            ),
            (command,),
        )
    command = ExecutionCommand(
        CommandKind.CANCEL_ENTRY_REMAINDER,
        f"cancel:{execution.client_order_id}:{reason}",
        execution.remaining_quantity,
        broker_order_id=execution.broker_order_id,
    )
    return Transition(
        replace(
            execution,
            state=PaperExecutionState.CANCEL_PENDING,
            cancel_requested=True,
            risk_increase_frozen=True,
        ),
        (command,),
    )


def engage_kill_switch(execution: PaperExecution) -> Transition:
    return request_cancel(execution, reason="kill-switch")


def confirm_protection(execution: PaperExecution, *, protected_quantity: int) -> Transition:
    """Record broker-confirmed stop coverage without inventing protection locally."""
    if protected_quantity < execution.protected_quantity:
        return Transition(execution, discrepancy_codes=("PROTECTED_QUANTITY_DECREASED",))
    if protected_quantity > execution.filled_quantity:
        codes = tuple(dict.fromkeys((*execution.discrepancy_codes, "PROTECTION_EXCEEDS_FILL")))
        return Transition(
            replace(execution, state=PaperExecutionState.QUARANTINED, discrepancy_codes=codes),
            discrepancy_codes=("PROTECTION_EXCEEDS_FILL",),
        )
    return Transition(
        replace(
            execution,
            protected_quantity=protected_quantity,
            risk_increase_frozen=protected_quantity < execution.filled_quantity,
        )
    )


def _identity_discrepancies(
    execution: PaperExecution, plan: PaperTradePlan, observation: BrokerOrderObservation
) -> list[str]:
    codes: list[str] = []
    if observation.client_order_id != execution.client_order_id:
        codes.append("CLIENT_ORDER_ID_MISMATCH")
    if execution.broker_order_id not in {None, observation.broker_order_id}:
        codes.append("BROKER_ORDER_ID_CHANGED")
    if observation.symbol != plan.symbol:
        codes.append("SYMBOL_MISMATCH")
    if observation.side != "BUY":
        codes.append("SIDE_MISMATCH")
    if observation.requested_quantity != execution.requested_quantity:
        codes.append("REQUESTED_QUANTITY_MISMATCH")
    if observation.limit_price > plan.maximum_entry:
        codes.append("LIMIT_ABOVE_PLAN_MAXIMUM")
    if not 0 <= observation.cumulative_filled_quantity <= execution.requested_quantity:
        codes.append("FILLED_QUANTITY_OUT_OF_BOUNDS")
    return codes


def apply_broker_observation(
    execution: PaperExecution,
    plan: PaperTradePlan,
    observation: BrokerOrderObservation,
) -> Transition:
    """Merge a broker observation monotonically and emit protection work for new fills."""
    _require_aware(observation.observed_at, "observation.observed_at")
    if not execution.submission_requested:
        return Transition(
            replace(
                execution,
                state=PaperExecutionState.QUARANTINED,
                discrepancy_codes=("BROKER_ORDER_WITHOUT_LOCAL_SUBMISSION",),
            ),
            discrepancy_codes=("BROKER_ORDER_WITHOUT_LOCAL_SUBMISSION",),
        )
    identity_codes = _identity_discrepancies(execution, plan, observation)
    if identity_codes:
        codes = tuple(dict.fromkeys((*execution.discrepancy_codes, *identity_codes)))
        return Transition(
            replace(execution, state=PaperExecutionState.QUARANTINED, discrepancy_codes=codes),
            discrepancy_codes=tuple(identity_codes),
        )
    if (
        execution.last_broker_observed_at is not None
        and observation.observed_at < execution.last_broker_observed_at
    ):
        return Transition(execution, discrepancy_codes=("STALE_BROKER_OBSERVATION_IGNORED",))
    if observation.cumulative_filled_quantity < execution.filled_quantity:
        codes = tuple(
            dict.fromkeys((*execution.discrepancy_codes, "FILLED_QUANTITY_DECREASED"))
        )
        return Transition(
            replace(execution, state=PaperExecutionState.QUARANTINED, discrepancy_codes=codes),
            discrepancy_codes=("FILLED_QUANTITY_DECREASED",),
        )
    filled = observation.cumulative_filled_quantity
    fill_increased = filled > execution.filled_quantity
    forced_codes: list[str] = []
    if execution.risk_increase_frozen and fill_increased:
        forced_codes.append("FILL_INCREASED_WHILE_RISK_FROZEN")
    status_shape_valid = {
        BrokerOrderStatus.ACCEPTED: filled == 0,
        BrokerOrderStatus.NEW: filled == 0,
        BrokerOrderStatus.PARTIALLY_FILLED: 0 < filled < execution.requested_quantity,
        BrokerOrderStatus.FILLED: filled == execution.requested_quantity,
        BrokerOrderStatus.CANCEL_PENDING: filled < execution.requested_quantity,
        BrokerOrderStatus.CANCELED: filled < execution.requested_quantity,
        BrokerOrderStatus.EXPIRED: filled < execution.requested_quantity,
        BrokerOrderStatus.REJECTED: filled == 0,
    }[observation.status]
    if not status_shape_valid:
        codes = tuple(dict.fromkeys((*execution.discrepancy_codes, "BROKER_STATUS_FILL_MISMATCH")))
        return Transition(
            replace(execution, state=PaperExecutionState.QUARANTINED, discrepancy_codes=codes),
            discrepancy_codes=("BROKER_STATUS_FILL_MISMATCH",),
        )

    terminal_fill_correction = (
        execution.state
        in {
            PaperExecutionState.CANCELED,
            PaperExecutionState.EXPIRED,
            PaperExecutionState.QUARANTINED,
        }
        and fill_increased
    )
    if execution.state in _TERMINAL_STATES and not terminal_fill_correction:
        is_duplicate = (
            observation.status is execution.last_broker_status
            and filled == execution.filled_quantity
            and observation.broker_order_id == execution.broker_order_id
        )
        if is_duplicate:
            return Transition(execution)
        if (
            execution.state is PaperExecutionState.QUARANTINED
            and observation.status in _TERMINAL_BROKER_STATUSES
            and filled == execution.filled_quantity
            and execution.broker_order_id in {None, observation.broker_order_id}
        ):
            # PS-101: the order of a quarantined entry reached a terminal broker
            # status without a fill change (e.g. its remainder cancel landed).
            # Record the broker fact; the entry stays QUARANTINED and frozen.
            return Transition(
                replace(
                    execution,
                    broker_order_id=observation.broker_order_id,
                    last_broker_observed_at=observation.observed_at,
                    last_broker_status=observation.status,
                )
            )
        codes = tuple(dict.fromkeys((*execution.discrepancy_codes, "TERMINAL_STATE_REGRESSION")))
        return Transition(
            replace(execution, state=PaperExecutionState.QUARANTINED, discrepancy_codes=codes),
            discrepancy_codes=("TERMINAL_STATE_REGRESSION",),
        )
    if terminal_fill_correction:
        forced_codes.append("TERMINAL_FILL_INCREASE_REQUIRES_PROTECTION")

    state = {
        BrokerOrderStatus.ACCEPTED: PaperExecutionState.SUBMITTED,
        BrokerOrderStatus.NEW: PaperExecutionState.SUBMITTED,
        BrokerOrderStatus.PARTIALLY_FILLED: PaperExecutionState.PARTIALLY_FILLED,
        BrokerOrderStatus.FILLED: PaperExecutionState.FILLED,
        BrokerOrderStatus.CANCEL_PENDING: PaperExecutionState.CANCEL_PENDING,
        BrokerOrderStatus.CANCELED: PaperExecutionState.CANCELED,
        BrokerOrderStatus.EXPIRED: PaperExecutionState.EXPIRED,
        BrokerOrderStatus.REJECTED: PaperExecutionState.REJECTED,
    }[observation.status]
    if observation.status is BrokerOrderStatus.CANCEL_PENDING:
        forced_cancel_requested = True
    else:
        forced_cancel_requested = execution.cancel_requested
    if execution.state is PaperExecutionState.CANCEL_PENDING and state in {
        PaperExecutionState.SUBMITTED,
        PaperExecutionState.PARTIALLY_FILLED,
    }:
        state = PaperExecutionState.CANCEL_PENDING
    if forced_cancel_requested and state in {
        PaperExecutionState.SUBMITTED,
        PaperExecutionState.PARTIALLY_FILLED,
    }:
        state = PaperExecutionState.CANCEL_PENDING
    if forced_codes:
        state = PaperExecutionState.QUARANTINED
    commands: list[ExecutionCommand] = []
    if fill_increased:
        commands.append(
            ExecutionCommand(
                CommandKind.ENSURE_PROTECTIVE_STOP,
                f"protect:{execution.client_order_id}:{filled}",
                filled - execution.filled_quantity,
                broker_order_id=observation.broker_order_id,
                order_type="STOP_MARKET",
                time_in_force="GTC",
                protective_stop_price=plan.initial_stop,
            )
        )
    # PS-106: a BUY that is terminal at the broker has nothing left to cancel.
    cancel_needed = (
        observation.status not in _TERMINAL_BROKER_STATUSES
        and filled < execution.requested_quantity
        and (forced_cancel_requested or filled > 0)
    )
    if cancel_needed:
        commands.append(
            ExecutionCommand(
                CommandKind.CANCEL_ENTRY_REMAINDER,
                f"cancel:{execution.client_order_id}:protection-pending",
                execution.requested_quantity - filled,
                broker_order_id=observation.broker_order_id,
            )
        )
    discrepancy_codes = tuple(
        dict.fromkeys((*execution.discrepancy_codes, *forced_codes))
    )
    return Transition(
        replace(
            execution,
            state=state,
            broker_order_id=observation.broker_order_id,
            filled_quantity=filled,
            cancel_requested=(
                forced_cancel_requested or 0 < filled < execution.requested_quantity
            ),
            risk_increase_frozen=filled > execution.protected_quantity,
            last_broker_observed_at=observation.observed_at,
            last_broker_status=observation.status,
            discrepancy_codes=discrepancy_codes,
        ),
        tuple(commands),
        tuple(forced_codes),
    )


def reconcile_execution(
    execution: PaperExecution,
    plan: PaperTradePlan,
    broker_order: BrokerOrderObservation | None,
    *,
    broker_position_quantity: int,
    protected_quantity: int,
) -> ReconciliationReport:
    if broker_position_quantity < 0 or protected_quantity < 0:
        raise ValueError("Broker position and protected quantities must be non-negative.")
    codes: list[str] = []
    broker_filled: int | None = None
    if execution.submission_requested and broker_order is None:
        codes.append("LOCAL_SUBMISSION_MISSING_AT_BROKER")
    elif not execution.submission_requested and broker_order is not None:
        codes.append("BROKER_ORDER_WITHOUT_LOCAL_SUBMISSION")
    elif broker_order is not None:
        broker_filled = broker_order.cumulative_filled_quantity
        codes.extend(_identity_discrepancies(execution, plan, broker_order))
        if broker_filled != execution.filled_quantity:
            codes.append("LOCAL_BROKER_FILL_MISMATCH")
        if (
            execution.last_broker_status is not None
            and broker_order.status is not execution.last_broker_status
        ):
            codes.append("LOCAL_BROKER_STATUS_MISMATCH")
    if broker_position_quantity != execution.filled_quantity:
        codes.append("POSITION_FILL_MISMATCH")
    if protected_quantity < broker_position_quantity:
        codes.append("UNPROTECTED_FILLED_QUANTITY")
    if protected_quantity > broker_position_quantity:
        codes.append("PROTECTION_EXCEEDS_POSITION")
    unique_codes = tuple(dict.fromkeys(codes))
    return ReconciliationReport(
        clean=not unique_codes,
        discrepancy_codes=unique_codes,
        local_filled_quantity=execution.filled_quantity,
        broker_filled_quantity=broker_filled,
        broker_position_quantity=broker_position_quantity,
        protected_quantity=protected_quantity,
    )


def build_review_report(
    execution: PaperExecution,
    eligibility: EligibilityReview,
    reconciliation: ReconciliationReport,
) -> ExecutionReviewReport:
    discrepancies = tuple(
        dict.fromkeys((*execution.discrepancy_codes, *reconciliation.discrepancy_codes))
    )
    return ExecutionReviewReport(
        setup_key=execution.setup_key,
        plan_decision_hash=execution.plan_decision_hash,
        state=execution.state.value,
        eligibility_outcome=eligibility.outcome.value,
        eligibility_reasons=eligibility.reasons,
        gate_checks=eligibility.gate_checks,
        submission_requested=execution.submission_requested,
        requested_quantity=execution.requested_quantity,
        filled_quantity=execution.filled_quantity,
        remaining_quantity=execution.remaining_quantity,
        protected_quantity=reconciliation.protected_quantity,
        broker_order_bound=execution.broker_order_id is not None,
        cancel_requested=execution.cancel_requested,
        risk_increase_frozen=execution.risk_increase_frozen,
        reconciliation_clean=reconciliation.clean,
        discrepancy_codes=discrepancies,
        safe_to_submit=(
            eligibility.outcome is EligibilityOutcome.ELIGIBLE
            and reconciliation.clean
            and not execution.submission_requested
            and execution.state is PaperExecutionState.PUBLISHED
        ),
    )
