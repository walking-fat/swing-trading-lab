"""Pure Champion V1 Paper exit lifecycle.

The state machine consumes complete, current facts and returns immutable state
and commands. It performs no I/O and grants no broker authority.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.planning import CHAMPION_PORTFOLIO, PaperTradePlan
from swing_trading_assistant.strategy.champion_v1.pricing import (
    round_down_cent,
    round_up_cent,
)
from swing_trading_assistant.strategy.exit_policy import (
    EXECUTABLE_EXIT_POLICIES,
    TRAILING_V2_MAX_SESSIONS,
    TRAILING_V2_POLICY,
    chandelier_stop,
    plan_exit_contract,
    time_exit_due,
)

_NEW_YORK = ZoneInfo("America/New_York")
_BROKER_FACT_MAX_AGE = timedelta(seconds=5)
_LAST_TRADE_MAX_AGE = timedelta(seconds=5)
# A runner-stop raise whose atomic replace the broker refused is retried on a
# later cycle with a fresh command identity (":rr<n>"). After this many
# refusals for one exit, later raises use cancel-then-submit (PS-088).
# trailing-dead-money-v2 counts the bound per raise episode instead (one target
# level; see refused_replaces_counted) and never falls back to cancel-then-submit.
MAX_REFUSED_STOP_REPLACES = 2
# v2 only: an absolute cap on one exit's refusal history (two per held session),
# so the per-episode bound can never grow the durable snapshot without limit.
MAX_V2_REFUSED_STOP_REPLACES_TOTAL = MAX_REFUSED_STOP_REPLACES * TRAILING_V2_MAX_SESSIONS
# PS-104: a full exit cancels the GTC stop and then sends one market sell for
# the whole position (Alpaca cannot hold a stop and a sell against the same
# shares). While that journaled sell is working and covers exactly the held
# quantity the position is EXIT_IN_PROGRESS, not unprotected, for at most this
# long after the sell was submitted. Regular-session market sells normally
# fill in seconds; the slowest observed (SNOW 2026-10-15, three partial fills)
# took ~5 min and CRWD 2026-10-13 ~3 min, so 10 min is twice the worst case and
# matches the health check's 10-minute sustain windows. After it the position
# is UNPROTECTED_POSITION again (critical), whatever the sell is doing.
PLANNED_EXIT_SELL_WINDOW = timedelta(minutes=10)
# Broker submitted_at versus the worker clock: tolerate the same skew as fact age.
_PLANNED_EXIT_SELL_CLOCK_SKEW = timedelta(seconds=5)


class EntryIntentStatus(StrEnum):
    WORKING = "WORKING"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"

    @property
    def terminal(self) -> bool:
        return self is not EntryIntentStatus.WORKING


class PaperExitPhase(StrEnum):
    AWAITING_ENTRY_TERMINAL = "AWAITING_ENTRY_TERMINAL"
    ENTRY_CANCEL_PENDING = "ENTRY_CANCEL_PENDING"
    INITIAL_PROTECTION = "INITIAL_PROTECTION"
    FIRST_REDUCTION_PENDING = "FIRST_REDUCTION_PENDING"
    RUNNER = "RUNNER"
    RUNNER_STOP_PENDING = "RUNNER_STOP_PENDING"
    PROTECTION_RESTORE_PENDING = "PROTECTION_RESTORE_PENDING"
    FULL_EXIT_PENDING = "FULL_EXIT_PENDING"
    PROTECTIVE_EXIT_PENDING = "PROTECTIVE_EXIT_PENDING"
    CLOSED = "CLOSED"
    QUARANTINED = "QUARANTINED"


class PaperExitCommandKind(StrEnum):
    CANCEL_ENTRY_REMAINDER = "CANCEL_ENTRY_REMAINDER"
    FIRST_REDUCTION = "FIRST_REDUCTION"
    RAISE_RUNNER_STOP = "RAISE_RUNNER_STOP"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"
    EVENT_EXIT = "EVENT_EXIT"
    TIME_EXIT = "TIME_EXIT"
    RESTORE_PRIOR_PROTECTION = "RESTORE_PRIOR_PROTECTION"


@dataclass(frozen=True, slots=True)
class EntryFillFact:
    fill_id: str
    quantity: int
    price: Decimal
    filled_at: datetime


@dataclass(frozen=True, slots=True)
class ExitObservation:
    """Current facts from validated market, event, and broker snapshots."""

    setup_key: str
    plan_decision_hash: str
    symbol: str
    observed_at: datetime
    broker_observed_at: datetime
    broker_snapshot_complete: bool
    event_snapshot_current: bool
    market_snapshot_current: bool
    regular_session_open: bool
    entry_client_order_id: str
    entry_intent_status: EntryIntentStatus
    entry_fills: tuple[EntryFillFact, ...]
    broker_position_quantity: int
    broker_available_long_quantity: int
    aggregate_open_sell_quantity: int
    confirmed_protective_quantity: int
    confirmed_stop: Decimal | None
    protective_triggered_or_filled: bool
    emergency_exit_required: bool
    mandatory_event_exit_due: bool
    holding_day: int
    last_trade: Decimal | None
    last_trade_at: datetime | None
    highest_complete_close: Decimal | None
    highest_complete_close_at: datetime | None
    first_reduction_filled_quantity: int = 0
    first_reduction_client_order_id: str | None = None
    first_reduction_order_terminal: bool = False
    runner_stop_client_order_id: str | None = None
    runner_stop_order_terminal: bool = False
    full_exit_client_order_id: str | None = None
    full_exit_order_terminal: bool = False
    # PS-104: unfilled quantity of the journaled full-exit sell while it works
    # (0 when absent or terminal) and its broker submission time.
    full_exit_open_quantity: int = 0
    full_exit_submitted_at: datetime | None = None
    # W-42 (A): the same facts for the journaled FIRST_REDUCTION market sell.
    first_reduction_open_quantity: int = 0
    first_reduction_submitted_at: datetime | None = None
    action_evidence: ExitActionEvidence | None = None
    completed_closes: tuple[Decimal, ...] = ()
    completed_closes_at: datetime | None = None
    completed_closes_expected_at: datetime | None = None
    session_close_at: datetime | None = None
    # Close time of the latest completed session covered by the highest
    # complete close (W-04). A trailing-dead-money-v2 raise requires it to equal
    # completed_closes_expected_at; anything older is stale and never raises.
    complete_close_through_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PriorProtection:
    """Exact already-approved stop identity, persisted before any release."""

    original_command_id: str
    stop_price: Decimal
    quantity: int
    client_order_id: str
    broker_order_id: str
    original_kind: str | None = None
    root_command_id: str | None = None
    additional_stops: tuple[tuple[str, str, int], ...] = ()

    def __post_init__(self) -> None:
        identities = self.stop_identities
        if (
            not isinstance(self.stop_price, Decimal)
            or not self.stop_price.is_finite()
            or self.stop_price <= 0
            or len(identities) > 100
            or any(
                not isinstance(client, str)
                or not client
                or not isinstance(broker, str)
                or not broker
                or type(quantity) is not int
                or quantity <= 0
                for client, broker, quantity in identities
            )
            or len({item[0] for item in identities}) != len(identities)
            or len({item[1] for item in identities}) != len(identities)
        ):
            raise ValueError("Invalid original protection identity set")

    @property
    def stop_identities(self) -> tuple[tuple[str, str, int], ...]:
        return ((self.client_order_id, self.broker_order_id, self.quantity), *self.additional_stops)

    @property
    def total_quantity(self) -> int:
        return sum(item[2] for item in self.stop_identities)


@dataclass(frozen=True, slots=True)
class PaperExitCommand:
    command_id: str
    idempotency_key: str
    kind: PaperExitCommandKind
    symbol: str
    quantity: int
    reduce_only: bool
    stop_price: Decimal | None = None
    required_protective_release_quantity: int = 0
    maximum_aggregate_sell_quantity: int = 0
    action_evidence: ExitActionEvidence | None = None
    compensation: PriorProtection | None = None


@dataclass(frozen=True, slots=True)
class HoldEvaluation:
    """Immutable evidence for a completed conditional time-exit evaluation."""

    policy: str
    holding_day: int
    observed_at: datetime
    closes: tuple[Decimal, ...]
    complete_at: datetime
    expected_complete_at: datetime
    actual_entry: Decimal
    initial_risk: Decimal
    time_exit_due: bool
    session_close_at: datetime | None = None

    def __post_init__(self) -> None:
        if (
            self.policy != "conditional-hold-v1"
            or type(self.holding_day) is not int or self.holding_day < 10
            or type(self.time_exit_due) is not bool
            or not isinstance(self.closes, tuple) or len(self.closes) != 6
            or any(not isinstance(v, Decimal) or not v.is_finite() or v <= 0
                   for v in (*self.closes, self.actual_entry, self.initial_risk))
            or any(not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None
                   for v in (self.observed_at, self.complete_at, self.expected_complete_at))
        ):
            raise ValueError("Invalid conditional hold evaluation evidence")
        if self.session_close_at is not None and (
            not isinstance(self.session_close_at, datetime)
            or self.session_close_at.tzinfo is None
            or self.session_close_at.utcoffset() is None
        ):
            raise ValueError("Invalid hold session close")
        cutoff = self.observed_at.astimezone(_NEW_YORK).replace(
            hour=15, minute=45, second=0, microsecond=0
        )
        if self.session_close_at is not None:
            cutoff = min(cutoff, self.session_close_at - timedelta(minutes=15))
        if (
            self.complete_at != self.expected_complete_at
            or self.complete_at >= self.observed_at
            or self.complete_at.astimezone(_NEW_YORK).date()
            >= self.observed_at.astimezone(_NEW_YORK).date()
            or (self.holding_day == 10
                and self.observed_at < cutoff)
            or self.time_exit_due != time_exit_due(
                policy=self.policy, holding_day=self.holding_day,
                observed_at=self.observed_at, entry=self.actual_entry,
                initial_risk=self.initial_risk, closes=self.closes,
                complete_at=self.complete_at, expected_complete_at=self.expected_complete_at,
                session_close_at=self.session_close_at,
            )
        ):
            raise ValueError("Conditional hold evaluation does not reproduce")


@dataclass(frozen=True, slots=True)
class PaperExit:
    setup_key: str
    plan_decision_hash: str
    symbol: str
    entry_client_order_id: str
    phase: PaperExitPhase = PaperExitPhase.AWAITING_ENTRY_TERMINAL
    frozen_entry_fills: tuple[EntryFillFact, ...] = ()
    frozen_entry_quantity: int = 0
    frozen_entry_notional: Decimal = Decimal("0")
    actual_entry: Decimal | None = None
    initial_risk: Decimal | None = None
    first_target: Decimal | None = None
    first_reduction_quantity: int | None = None
    first_reduction_filled_quantity: int = 0
    previous_confirmed_stop: Decimal | None = None
    pending_runner_stop: Decimal | None = None
    pending_command_id: str | None = None
    pending_full_exit_kind: PaperExitCommandKind | None = None
    pending_full_exit_quantity: int | None = None
    last_broker_position_quantity: int | None = None
    last_observed_at: datetime | None = None
    discrepancy_codes: tuple[str, ...] = ()
    observation_evidence_version: int = 0
    last_full_trade_observed_at: datetime | None = None
    restore_context: PriorProtection | None = None
    restored_actions: tuple[tuple[str, str, str, str], ...] = ()
    hold_evaluation: HoldEvaluation | None = None
    # Command IDs of runner raises whose broker replace was refused (PS-088).
    refused_stop_replaces: tuple[str, ...] = ()
    # trailing-dead-money-v2 only: the target stop of each refused raise, parallel
    # to refused_stop_replaces (empty for every other policy).
    refused_stop_targets: tuple[Decimal, ...] = ()


def refused_replaces_counted(
    exit: PaperExit, exit_policy: str, stop_price: Decimal | None
) -> int:
    """Refusals that count against MAX_REFUSED_STOP_REPLACES for a raise to stop_price.

    Legacy policies count every refusal of the exit (PS-088, unchanged). A v2
    raise counts only refusals in its raise episode: those whose target was this
    stop or higher. The v2 target only rises, so a raise to a new higher level
    starts a fresh bound, while a retry at the same level stays bounded. The
    command identity (":rr<n>") still uses the whole history, so no identity is
    ever reused. Anything inconsistent counts as spent (fail closed: the prior
    stop keeps protecting).
    """
    history = exit.refused_stop_replaces
    if not history or exit_policy != TRAILING_V2_POLICY:
        return len(history)
    targets = exit.refused_stop_targets
    if (
        stop_price is None
        or len(targets) != len(history)
        or len(history) >= MAX_V2_REFUSED_STOP_REPLACES_TOTAL
    ):
        return max(len(history), MAX_REFUSED_STOP_REPLACES)
    return sum(1 for target in targets if target >= stop_price)


def refused_replace_key_suffix(exit: PaperExit, kind: PaperExitCommandKind) -> str:
    """The command-identity suffix that makes a retried runner raise distinct."""
    if kind is not PaperExitCommandKind.RAISE_RUNNER_STOP or not exit.refused_stop_replaces:
        return ""
    return f":rr{len(exit.refused_stop_replaces)}"


def last_full_trade_observation(exit: PaperExit) -> datetime | None:
    """Legacy snapshots had one clock; v1 must never infer trade freshness from broker work."""
    if exit.observation_evidence_version == 0:
        return exit.last_observed_at
    return exit.last_full_trade_observed_at


@dataclass(frozen=True, slots=True)
class PaperExitTransition:
    exit: PaperExit
    commands: tuple[PaperExitCommand, ...] = ()
    discrepancy_codes: tuple[str, ...] = ()


def new_paper_exit(plan: PaperTradePlan) -> PaperExit:
    """Create an inert exit lifecycle bound to one immutable Champion plan."""
    _validate_plan_lifecycle(plan)
    return PaperExit(
        setup_key=plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
    )


def observed_pristine_entry_placeholder(exit: PaperExit, plan: PaperTradePlan) -> bool:
    """PS-107: a pre-entry exit placeholder that only recorded zero-exposure observations.

    Exit supervision observes every placeholder each cycle. Observing zero
    exposure advances only observation bookkeeping: the observation time, the
    zero broker position, and the evidence format version (with its trade
    evidence time). Any other difference from a new placeholder is real state.
    """
    return exit.last_broker_position_quantity in (None, 0) and replace(
        exit,
        last_observed_at=None,
        last_broker_position_quantity=None,
        observation_evidence_version=0,
        last_full_trade_observed_at=None,
    ) == new_paper_exit(plan)


def apply_exit_observation(
    exit: PaperExit, plan: PaperTradePlan, observation: ExitObservation,
) -> PaperExitTransition:
    """Stamp audit only after all lifecycle and action-authority checks accept."""
    transition = _apply_with_action_evidence(exit, plan, observation)
    accepted = transition.exit
    if (
        plan.exit_lifecycle.exit_policy != "conditional-hold-v1"
        or transition.discrepancy_codes or accepted.discrepancy_codes
        or exit.phase in {
            PaperExitPhase.CLOSED, PaperExitPhase.QUARANTINED,
            PaperExitPhase.FULL_EXIT_PENDING, PaperExitPhase.PROTECTIVE_EXIT_PENDING,
            PaperExitPhase.PROTECTION_RESTORE_PENDING,
        }
        or accepted.phase in {PaperExitPhase.CLOSED, PaperExitPhase.QUARANTINED}
        or accepted.last_observed_at != observation.observed_at
        or not observation.regular_session_open
        or not observation.entry_intent_status.terminal
        or observation.protective_triggered_or_filled
        or observation.emergency_exit_required or observation.mandatory_event_exit_due
        or accepted.actual_entry is None or accepted.initial_risk is None
        or observation.completed_closes_at is None
        or observation.completed_closes_expected_at is None
        or _observation_codes(exit, plan, observation)
    ):
        return transition
    try:
        audit = HoldEvaluation(
            policy=plan.exit_lifecycle.exit_policy,
            holding_day=observation.holding_day, observed_at=observation.observed_at,
            closes=observation.completed_closes, complete_at=observation.completed_closes_at,
            expected_complete_at=observation.completed_closes_expected_at,
            actual_entry=accepted.actual_entry, initial_risk=accepted.initial_risk,
            time_exit_due=_time_exit_due(observation, plan, accepted),
            session_close_at=observation.session_close_at or (
                observation.action_evidence.session_close_at
                if observation.action_evidence is not None else None
            ),
        )
    except ValueError:
        # Missing, stale, malformed or pre-cutoff facts cannot create an approval.
        return transition
    return replace(transition, exit=replace(accepted, hold_evaluation=audit))


def _apply_with_action_evidence(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    """Validate selected v1 authority without changing legacy replay behavior."""
    evidence = observation.action_evidence
    if evidence is None:
        return _apply_exit_observation(exit, plan, observation)
    codes = list(evidence.validation_codes(observation.observed_at))
    if not observation.broker_snapshot_complete:
        codes.append("BROKER_SNAPSHOT_INCOMPLETE")
    if not observation.event_snapshot_current:
        codes.append("EVENT_SNAPSHOT_STALE")
    if (
        not observation.regular_session_open
        and evidence.action is not ExitEvidenceAction.BROKER_RECONCILIATION
    ):
        codes.append("ACTION_SESSION_CLOSED")
    if (
        evidence.plan_decision_hash != plan.decision_hash
        or evidence.symbol != plan.symbol
        or evidence.evaluated_at != observation.observed_at
        or evidence.broker_observed_at != observation.broker_observed_at
        or evidence.trade_at != observation.last_trade_at
        or evidence.last_trade != observation.last_trade
        or evidence.complete_close != observation.highest_complete_close
        or evidence.complete_close_at != observation.highest_complete_close_at
    ):
        codes.append("ACTION_EVIDENCE_OBSERVATION_MISMATCH")
    if codes:
        return _action_blocked(exit, observation, codes, plan)
    if (
        evidence.action is ExitEvidenceAction.TRADE_TARGET
        and exit.first_reduction_quantity is not None
        and 0 < exit.first_reduction_filled_quantity < exit.first_reduction_quantity
        and exit.phase is PaperExitPhase.INITIAL_PROTECTION
    ):
        return _action_blocked(exit, observation, ["PARTIAL_REDUCTION_REVIEW_REQUIRED"], plan)
    transition = _apply_exit_observation(exit, plan, observation)
    retried_commands = []
    for command in transition.commands:
        completed_restores = [r for r in exit.restored_actions if r[0] == command.kind.value]
        if len(completed_restores) >= 2:
            return _action_blocked(exit, observation, ["ACTION_RETRY_EXHAUSTED"], plan)
        if completed_restores:
            key = command.idempotency_key + ":retry1"
            identity = client_order_id_for(key)
            command = replace(command, idempotency_key=key, command_id=identity)
            transition = replace(
                transition, exit=replace(transition.exit, pending_command_id=identity)
            )
        retried_commands.append(command)
    transition = replace(transition, commands=tuple(retried_commands))
    for command in transition.commands:
        codes.extend(
            evidence.command_codes(
                command.kind.value,
                plan_decision_hash=plan.decision_hash,
                symbol=plan.symbol,
                now=observation.observed_at,
                proposed_stop=command.stop_price,
            )
        )
    if codes:
        return _action_blocked(exit, observation, codes, plan)
    # Even valid broker/runner work cannot renew trade-dependent admission grace.
    full_at = last_full_trade_observation(exit)
    if (
        evidence.action is ExitEvidenceAction.TRADE_TARGET
        and evidence.trade_current(observation.observed_at)
        and not replace(evidence, action=ExitEvidenceAction.TRADE_TARGET).validation_codes(
            observation.observed_at
        )
    ):
        full_at = observation.observed_at
    return replace(
        transition,
        exit=replace(
            transition.exit,
            observation_evidence_version=1,
            last_full_trade_observed_at=full_at,
        ),
        commands=tuple(
            replace(command, action_evidence=evidence) for command in transition.commands
        ),
    )


def _action_blocked(
    exit: PaperExit, observation: ExitObservation, codes: list[str],
    plan: PaperTradePlan | None = None,
) -> PaperExitTransition:
    if (
        observation.emergency_exit_required
        or observation.mandatory_event_exit_due
        or _time_exit_due(observation, plan, exit)
    ):
        codes = ["EXIT_REQUIRED_BLOCKED", *codes]
    return PaperExitTransition(exit, discrepancy_codes=tuple(dict.fromkeys(codes)))


def _apply_exit_observation(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    """Apply one complete observation under the documented exit precedence."""
    if initial_protection_quarantine(exit, plan):
        # Only the historical pre-handoff race may recover, and only after the
        # entry workflow has installed broker-confirmed initial protection.
        pristine = new_paper_exit(plan)
        if (
            not _observation_codes(pristine, plan, observation)
            and observation.entry_intent_status.terminal
            and observation.broker_position_quantity > 0
            and observation.confirmed_protective_quantity == observation.broker_position_quantity
            and observation.confirmed_stop == plan.initial_stop
            and not observation.protective_triggered_or_filled
        ):
            frozen = _freeze_entry(
                replace(
                    pristine, last_broker_position_quantity=observation.broker_position_quantity
                ),
                plan,
                observation,
            )
            if isinstance(frozen, PaperExit):
                return PaperExitTransition(frozen)
        return PaperExitTransition(exit)
    if exit.phase in {PaperExitPhase.CLOSED, PaperExitPhase.QUARANTINED}:
        return PaperExitTransition(exit)
    codes = _observation_codes(exit, plan, observation)
    if codes:
        return _quarantine(exit, codes)

    if exit.frozen_entry_fills and observation.entry_fills != exit.frozen_entry_fills:
        return _quarantine(exit, ["FROZEN_ENTRY_FILLS_CHANGED"])
    if (
        exit.frozen_entry_fills
        and exit.last_broker_position_quantity is not None
        and observation.broker_position_quantity > exit.last_broker_position_quantity
    ):
        return _quarantine(exit, ["BROKER_POSITION_INCREASED_DURING_EXIT"])
    exit = replace(
        exit,
        last_broker_position_quantity=observation.broker_position_quantity,
    )

    if exit.phase is PaperExitPhase.FULL_EXIT_PENDING:
        assert exit.pending_full_exit_quantity is not None
        if observation.broker_position_quantity > exit.pending_full_exit_quantity:
            return _quarantine(exit, ["FULL_EXIT_POSITION_INCREASED"])
        if (
            observation.broker_position_quantity < exit.pending_full_exit_quantity
            and observation.full_exit_client_order_id != exit.pending_command_id
        ):
            return _quarantine(exit, ["FULL_EXIT_ORDER_ID_MISMATCH"])
        if observation.full_exit_order_terminal and observation.broker_position_quantity > 0:
            return _quarantine(exit, ["FULL_EXIT_TERMINAL_WITH_POSITION"])

    if (
        observation.broker_position_quantity == 0
        and not observation.entry_intent_status.terminal
        and exit.phase
        in {PaperExitPhase.AWAITING_ENTRY_TERMINAL, PaperExitPhase.ENTRY_CANCEL_PENDING}
    ):
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if observation.broker_position_quantity == 0:
        return PaperExitTransition(
            replace(
                exit,
                phase=PaperExitPhase.CLOSED,
                pending_command_id=None,
                pending_full_exit_kind=None,
                pending_full_exit_quantity=None,
                last_observed_at=observation.observed_at,
            )
        )

    if exit.phase is PaperExitPhase.PROTECTIVE_EXIT_PENDING:
        if not observation.protective_triggered_or_filled:
            return _quarantine(exit, ["PROTECTIVE_TRIGGER_REGRESSED"])
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if observation.protective_triggered_or_filled:
        return PaperExitTransition(
            replace(
                exit,
                phase=PaperExitPhase.PROTECTIVE_EXIT_PENDING,
                pending_command_id=None,
                pending_full_exit_kind=None,
                last_observed_at=observation.observed_at,
            )
        )
    if exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING:
        # Compensation confirmation is broker work, never a fresh strategy action.
        if observation.runner_stop_client_order_id == exit.pending_command_id:
            if (
                observation.confirmed_stop != exit.pending_runner_stop
                or observation.confirmed_protective_quantity != observation.broker_position_quantity
                or exit.restore_context is None
                or exit.restore_context.original_kind is None
                or exit.restore_context.root_command_id is None
            ):
                return _quarantine(exit, ["RESTORED_STOP_CONFIRMATION_MISMATCH"])
            reduced = (
                exit.first_reduction_quantity is not None
                and exit.first_reduction_filled_quantity >= exit.first_reduction_quantity
                and exit.first_reduction_filled_quantity > 0
            )
            if (
                exit.restore_context.original_kind
                in {
                    PaperExitCommandKind.TIME_EXIT.value,
                    PaperExitCommandKind.EVENT_EXIT.value,
                    PaperExitCommandKind.EMERGENCY_EXIT.value,
                }
                and observation.broker_position_quantity < exit.restore_context.total_quantity
            ):
                # Protection is restored, but a partial mandatory exit is still
                # an unresolved obligation, never a completed strategy action.
                return PaperExitTransition(
                    replace(exit, last_observed_at=observation.observed_at),
                    discrepancy_codes=("MANDATORY_PARTIAL_REVIEW_REQUIRED",),
                )
            assert observation.runner_stop_client_order_id is not None
            return PaperExitTransition(
                replace(
                    exit,
                    phase=(
                        PaperExitPhase.RUNNER
                        if reduced
                        or exit.restore_context.original_kind
                        == PaperExitCommandKind.RAISE_RUNNER_STOP.value
                        else PaperExitPhase.INITIAL_PROTECTION
                    ),
                    first_reduction_quantity=(
                        exit.first_reduction_quantity
                        if exit.first_reduction_filled_quantity
                        else None
                    ),
                    restored_actions=(
                        *exit.restored_actions,
                        (
                            exit.restore_context.original_kind,
                            exit.restore_context.root_command_id,
                            observation.runner_stop_client_order_id,
                            exit.restore_context.original_command_id,
                        ),
                    ),
                    restore_context=None,
                    previous_confirmed_stop=exit.pending_runner_stop,
                    pending_runner_stop=None,
                    pending_command_id=None,
                    last_observed_at=observation.observed_at,
                )
            )
        if observation.runner_stop_order_terminal:
            return _quarantine(exit, ["RESTORED_STOP_TERMINAL_UNCONFIRMED"])
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if observation.emergency_exit_required:
        return _request_full_exit(exit, observation, PaperExitCommandKind.EMERGENCY_EXIT)
    if exit.phase is PaperExitPhase.FULL_EXIT_PENDING:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))

    if not observation.entry_intent_status.terminal:
        return _while_entry_working(exit, plan, observation)

    current = exit
    if not current.frozen_entry_fills:
        frozen = _freeze_entry(current, plan, observation)
        if isinstance(frozen, PaperExitTransition):
            return frozen
        current = frozen

    position_codes = _position_shape_codes(current, observation)
    if position_codes:
        return _quarantine(current, position_codes)

    if observation.mandatory_event_exit_due:
        return _request_full_exit(current, observation, PaperExitCommandKind.EVENT_EXIT)
    if _time_exit_due(observation, plan, current):
        return _request_full_exit(current, observation, PaperExitCommandKind.TIME_EXIT)

    if current.phase is PaperExitPhase.FIRST_REDUCTION_PENDING:
        return _observe_first_reduction(current, plan, observation)
    if current.phase is PaperExitPhase.RUNNER_STOP_PENDING:
        return _observe_runner_stop(current, plan, observation)
    if current.phase is PaperExitPhase.RUNNER:
        return _consider_runner_stop(current, plan, observation)
    if _trailing_v2(plan):
        # No +1.5 R half-sell: the whole position trails from initial protection.
        return _consider_runner_stop(current, plan, observation)

    assert current.first_target is not None
    if (
        observation.regular_session_open
        and observation.last_trade is not None
        and (
            observation.action_evidence is None
            or observation.action_evidence.action is ExitEvidenceAction.TRADE_TARGET
        )
        and observation.last_trade >= current.first_target
    ):
        return _request_first_reduction(current, plan, observation)
    return PaperExitTransition(replace(current, last_observed_at=observation.observed_at))


def initial_protection_pending(
    exit: PaperExit, plan: PaperTradePlan, observation: ExitObservation
) -> bool:
    """Defer only missing initial protection still owned by entry recovery."""
    return (
        exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL
        and not exit.frozen_entry_fills
        and exit.pending_command_id is None
        and not exit.discrepancy_codes
        and _observation_codes(exit, plan, observation) == ["UNPROTECTED_POSITION"]
    )


def full_exit_sell_covers_position(exit: PaperExit, observation: ExitObservation) -> bool:
    """PS-104: EXIT_IN_PROGRESS, the planned cancel-then-sell window of a full exit.

    True only while this exit's own journaled full-exit market sell (client ID
    = the pending command, so its stop cancel was part of the same chain) is
    working, unfilled for exactly the held quantity, is the only open sell, and
    was submitted at most PLANNED_EXIT_SELL_WINDOW ago. Anything else (no sell,
    a terminal sell, a quantity gap, another open order, a missing or future
    submission time, the window spent) is not covered.
    """
    open_quantity = observation.full_exit_open_quantity
    position = observation.broker_position_quantity
    submitted_at = observation.full_exit_submitted_at
    observed_at = observation.observed_at
    if (
        exit.phase is not PaperExitPhase.FULL_EXIT_PENDING
        or exit.pending_command_id is None
        or exit.pending_full_exit_kind is None
        or exit.pending_full_exit_quantity is None
        or observation.full_exit_client_order_id != exit.pending_command_id
        or observation.full_exit_order_terminal is not False
        or any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (
                open_quantity,
                position,
                observation.aggregate_open_sell_quantity,
                observation.broker_available_long_quantity,
                observation.confirmed_protective_quantity,
            )
        )
        or not 0 < position <= exit.pending_full_exit_quantity
        or open_quantity != position
        or observation.aggregate_open_sell_quantity != position
        or observation.broker_available_long_quantity != 0
        or observation.confirmed_protective_quantity != 0
        or not isinstance(submitted_at, datetime)
        or submitted_at.tzinfo is None
        or submitted_at.utcoffset() is None
        or not isinstance(observed_at, datetime)
        or observed_at.tzinfo is None
        or observed_at.utcoffset() is None
    ):
        return False
    age = observed_at - submitted_at
    return -_PLANNED_EXIT_SELL_CLOCK_SKEW <= age <= PLANNED_EXIT_SELL_WINDOW


def full_exit_protection_restore_required(
    exit: PaperExit, plan: PaperTradePlan, observation: ExitObservation
) -> bool:
    """PS-104: this exit's full-exit sell ended with shares left and no stop.

    The sell was rejected, canceled or expired (possibly after partial fills),
    no sell of any kind is working and no stop protects the remaining shares.
    Only then may the application restore the exit's last protective stop for
    the remaining quantity. Every other observation fact must be valid; the
    application re-reads and re-verifies the broker before anything is sent.
    """
    if (
        exit.phase is not PaperExitPhase.FULL_EXIT_PENDING
        or exit.pending_command_id is None
        or exit.pending_full_exit_quantity is None
        or exit.discrepancy_codes
        or observation.full_exit_client_order_id != exit.pending_command_id
        or observation.full_exit_order_terminal is not True
        or observation.protective_triggered_or_filled is not False
        or observation.confirmed_stop is not None
    ):
        return False
    if [
        code for code in _observation_codes(exit, plan, observation)
        if code != "UNPROTECTED_POSITION"
    ]:
        return False
    return bool(
        0 < observation.broker_position_quantity <= exit.pending_full_exit_quantity
        and observation.aggregate_open_sell_quantity == 0
        and observation.confirmed_protective_quantity == 0
        and observation.full_exit_open_quantity == 0
        and observation.broker_available_long_quantity == observation.broker_position_quantity
    )


def _non_bool_ints(*values: object) -> bool:
    return not any(isinstance(value, bool) or not isinstance(value, int) for value in values)


def _aware_time(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def first_reduction_sell_covers_unprotected(exit: PaperExit, observation: ExitObservation) -> bool:
    """W-42 (A): EXIT_IN_PROGRESS for the +1.5 R half-sell (PS-078, NVDA 2026-10-02).

    A reduction cancels the whole stop, re-places a residual stop for the
    shares it keeps and sends one market sell for the rest. While that
    journaled sell (client ID = the pending command) works, unfilled for
    exactly the shares the residual stop does not cover, the residual stop is
    at the last confirmed price, the two together are the only open sells and
    the sell is inside PLANNED_EXIT_SELL_WINDOW, the uncovered shares are being
    sold, not unprotected. Anything else stays UNPROTECTED_POSITION.
    """
    open_quantity = observation.first_reduction_open_quantity
    position = observation.broker_position_quantity
    protective = observation.confirmed_protective_quantity
    submitted_at = observation.first_reduction_submitted_at
    observed_at = observation.observed_at
    if (
        exit.phase is not PaperExitPhase.FIRST_REDUCTION_PENDING
        or exit.pending_command_id is None
        or exit.first_reduction_quantity is None
        or exit.previous_confirmed_stop is None
        or observation.first_reduction_client_order_id != exit.pending_command_id
        or observation.first_reduction_order_terminal is not False
        or not _non_bool_ints(
            open_quantity,
            position,
            protective,
            observation.aggregate_open_sell_quantity,
            observation.broker_available_long_quantity,
        )
        or not 0 < open_quantity <= exit.first_reduction_quantity
        or open_quantity != position - protective
        or observation.confirmed_stop is None
        or observation.confirmed_stop != exit.previous_confirmed_stop
        or observation.aggregate_open_sell_quantity != position
        or observation.broker_available_long_quantity != 0
        or not _aware_time(submitted_at)
        or not _aware_time(observed_at)
    ):
        return False
    assert submitted_at is not None
    age = observed_at - submitted_at
    return -_PLANNED_EXIT_SELL_CLOCK_SKEW <= age <= PLANNED_EXIT_SELL_WINDOW


def first_reduction_protection_restore_required(
    exit: PaperExit, plan: PaperTradePlan, observation: ExitObservation
) -> bool:
    """W-42 (B): the reduction's market sell ended with shares the residual stop lacks.

    The journaled FIRST_REDUCTION sell is terminal (canceled, expired or
    rejected; possibly after partial fills), no sell of it works, the residual
    stop at the last confirmed price is the only open sell and the remaining
    uncovered shares are free. Only then may the application restore the
    released stop for exactly those shares. The application re-reads and
    re-verifies the broker before anything is sent.
    """
    quantity = exit.first_reduction_quantity
    if (
        exit.phase is not PaperExitPhase.FIRST_REDUCTION_PENDING
        or exit.pending_command_id is None
        or quantity is None
        or exit.previous_confirmed_stop is None
        or exit.discrepancy_codes
        or observation.first_reduction_client_order_id != exit.pending_command_id
        or observation.first_reduction_order_terminal is not True
        or observation.protective_triggered_or_filled is not False
        or not _non_bool_ints(
            observation.first_reduction_filled_quantity,
            observation.first_reduction_open_quantity,
            observation.broker_position_quantity,
            observation.broker_available_long_quantity,
            observation.aggregate_open_sell_quantity,
            observation.confirmed_protective_quantity,
        )
    ):
        return False
    if [
        code for code in _observation_codes(exit, plan, observation)
        if code != "UNPROTECTED_POSITION"
    ]:
        return False
    filled = observation.first_reduction_filled_quantity
    position = observation.broker_position_quantity
    protective = observation.confirmed_protective_quantity
    return bool(
        exit.first_reduction_filled_quantity <= filled < quantity
        and observation.first_reduction_open_quantity == 0
        and position == exit.frozen_entry_quantity - filled
        and observation.confirmed_stop == exit.previous_confirmed_stop
        and observation.aggregate_open_sell_quantity == protective
        and 0 < observation.broker_available_long_quantity == position - protective
        and observation.broker_available_long_quantity == quantity - filled
    )


def initial_protection_quarantine(exit: PaperExit, plan: PaperTradePlan) -> bool:
    """Recognize the exact pristine quarantine produced by the old handoff race."""
    return exit == replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.QUARANTINED,
        discrepancy_codes=("UNPROTECTED_POSITION", "EXIT_TRANSITION_NOT_ACTIONABLE"),
    )


def initial_protection_recovery_transition(
    previous: PaperExit, plan: PaperTradePlan, transition: PaperExitTransition
) -> bool:
    """Shared durable predecessor invariant; this transition grants no command."""
    current = transition.exit
    if (
        not initial_protection_quarantine(previous, plan)
        or transition.commands
        or transition.discrepancy_codes
        or not current.frozen_entry_fills
        or current.last_observed_at is None
        or current.last_observed_at.tzinfo is None
        or any(
            fill.quantity <= 0
            or not fill.price.is_finite()
            or not 0 < fill.price <= plan.maximum_entry
            or fill.filled_at.tzinfo is None
            or fill.filled_at > current.last_observed_at
            for fill in current.frozen_entry_fills
        )
    ):
        return False
    quantity = sum(fill.quantity for fill in current.frozen_entry_fills)
    if not 0 < quantity <= plan.quantity:
        return False
    actual, risk, target = _entry_metrics(plan, current.frozen_entry_fills)
    return actual is not None and current == replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.INITIAL_PROTECTION,
        frozen_entry_fills=current.frozen_entry_fills,
        frozen_entry_quantity=quantity,
        frozen_entry_notional=sum(
            (fill.price * fill.quantity for fill in current.frozen_entry_fills), Decimal(0)
        ),
        actual_entry=actual,
        initial_risk=risk,
        first_target=target,
        previous_confirmed_stop=plan.initial_stop,
        last_broker_position_quantity=quantity,
        last_observed_at=current.last_observed_at,
        observation_evidence_version=current.observation_evidence_version,
        last_full_trade_observed_at=current.last_full_trade_observed_at,
    )


def _while_entry_working(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    if exit.phase is PaperExitPhase.ENTRY_CANCEL_PENDING:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if _trailing_v2(plan):
        # The remainder cancel exists only to free the +1.5 R reduction; v2 has
        # none, so a working entry simply runs to its own terminal state.
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if not observation.entry_fills or not observation.regular_session_open:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if observation.action_evidence is not None and (
        observation.action_evidence.action is not ExitEvidenceAction.TRADE_TARGET
    ):
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    provisional_entry, _, provisional_target = _entry_metrics(plan, observation.entry_fills)
    if provisional_entry is None or provisional_target is None:
        return _quarantine(exit, ["ENTRY_FILL_METRICS_INVALID"])
    if observation.last_trade is None or observation.last_trade < provisional_target:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    filled = sum(fill.quantity for fill in observation.entry_fills)
    remainder = plan.quantity - filled
    if remainder <= 0:
        return _quarantine(exit, ["WORKING_ENTRY_HAS_NO_REMAINDER"])
    command = _command(
        exit,
        PaperExitCommandKind.CANCEL_ENTRY_REMAINDER,
        remainder,
        maximum_aggregate_sell_quantity=observation.broker_position_quantity,
    )
    return PaperExitTransition(
        replace(
            exit,
            phase=PaperExitPhase.ENTRY_CANCEL_PENDING,
            pending_command_id=command.command_id,
            last_observed_at=observation.observed_at,
        ),
        (command,),
    )


def _freeze_entry(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExit | PaperExitTransition:
    if not observation.entry_fills:
        return _quarantine(exit, ["TERMINAL_ENTRY_HAS_NO_FILLS"])
    actual_entry, initial_risk, first_target = _entry_metrics(plan, observation.entry_fills)
    if actual_entry is None or initial_risk is None or first_target is None:
        return _quarantine(exit, ["ENTRY_FILL_METRICS_INVALID"])
    quantity = sum(fill.quantity for fill in observation.entry_fills)
    if quantity != observation.broker_position_quantity:
        return _quarantine(exit, ["TERMINAL_ENTRY_POSITION_MISMATCH"])
    notional = sum((fill.price * fill.quantity for fill in observation.entry_fills), Decimal(0))
    return replace(
        exit,
        phase=PaperExitPhase.INITIAL_PROTECTION,
        frozen_entry_fills=observation.entry_fills,
        frozen_entry_quantity=quantity,
        frozen_entry_notional=notional,
        actual_entry=actual_entry,
        initial_risk=initial_risk,
        first_target=first_target,
        previous_confirmed_stop=observation.confirmed_stop,
        pending_command_id=None,
        last_observed_at=observation.observed_at,
    )


def _request_first_reduction(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    quantity = observation.broker_position_quantity // 2
    if quantity == 0:
        runner = replace(
            exit,
            phase=PaperExitPhase.RUNNER,
            first_reduction_quantity=0,
            first_reduction_filled_quantity=0,
            last_observed_at=observation.observed_at,
        )
        return _consider_runner_stop(runner, plan, observation)
    command = _sell_command(
        exit,
        observation,
        PaperExitCommandKind.FIRST_REDUCTION,
        quantity,
        protective_release=quantity,
    )
    if isinstance(command, PaperExitTransition):
        return command
    return PaperExitTransition(
        replace(
            exit,
            phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
            first_reduction_quantity=quantity,
            first_reduction_filled_quantity=0,
            pending_command_id=command.command_id,
            last_observed_at=observation.observed_at,
        ),
        (command,),
    )


def _observe_first_reduction(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    assert exit.first_reduction_quantity is not None
    filled = observation.first_reduction_filled_quantity
    if observation.first_reduction_client_order_id != exit.pending_command_id:
        return _quarantine(exit, ["FIRST_REDUCTION_ORDER_ID_MISMATCH"])
    if not exit.first_reduction_filled_quantity <= filled <= exit.first_reduction_quantity:
        return _quarantine(exit, ["FIRST_REDUCTION_FILL_MISMATCH"])
    expected_position = exit.frozen_entry_quantity - filled
    if observation.broker_position_quantity != expected_position:
        return _quarantine(exit, ["FIRST_REDUCTION_POSITION_MISMATCH"])
    current = replace(
        exit,
        first_reduction_filled_quantity=filled,
        last_observed_at=observation.observed_at,
    )
    if filled < exit.first_reduction_quantity:
        if observation.first_reduction_order_terminal:
            return _quarantine(current, ["FIRST_REDUCTION_TERMINAL_INCOMPLETE"])
        return PaperExitTransition(current)
    runner = replace(
        current,
        phase=PaperExitPhase.RUNNER,
        pending_command_id=None,
    )
    return _consider_runner_stop(runner, plan, observation)


def _trailing_v2(plan: PaperTradePlan) -> bool:
    return plan.exit_lifecycle.exit_policy == TRAILING_V2_POLICY


def _trailing_v2_highest_close(observation: ExitObservation) -> Decimal | None:
    """The highest completed close since entry, only when it is current.

    Current means: it covers every session completed before this observation
    (through == expected latest completed close) and nothing from the session in
    progress. Missing, partial or lagging close data is stale: no raise and no
    failure; the existing stop keeps protecting (PS-099).
    """
    close = observation.highest_complete_close
    close_at = observation.highest_complete_close_at
    through = observation.complete_close_through_at
    expected = observation.completed_closes_expected_at
    if close is None or close_at is None or through is None or expected is None:
        return None
    if any(value.tzinfo is None or value.utcoffset() is None
           for value in (close_at, through, expected)):
        return None
    if (
        through != expected
        or not close_at <= through < observation.observed_at
        or through.astimezone(_NEW_YORK).date()
        >= observation.observed_at.astimezone(_NEW_YORK).date()
    ):
        return None
    return close


def _consider_trailing_v2_stop(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    """trailing-dead-money-v2 chandelier (W-04), same arithmetic as the replay.

    After the first completed close >= entry + 1 R the stop is
    max(previous stop, highest completed close - 4 x ATR14 fixed at signal),
    rounded down to the cent, raised only. The raise reuses RAISE_RUNNER_STOP
    (atomic broker replace, PS-087/088); the stop is never lowered.
    """
    held = PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if (
        observation.action_evidence is not None
        and observation.action_evidence.action is ExitEvidenceAction.BROKER_RECONCILIATION
    ):
        return held
    if not observation.regular_session_open:
        return held
    if (
        observation.highest_complete_close_at is not None
        and observation.highest_complete_close_at > observation.observed_at
    ):
        return _quarantine(exit, ["COMPLETE_CLOSE_FROM_FUTURE"])
    if (
        exit.actual_entry is None
        or exit.initial_risk is None
        or observation.confirmed_stop is None
    ):
        return _quarantine(exit, ["RUNNER_STOP_INPUT_MISSING"])
    if (
        exit.previous_confirmed_stop is not None
        and observation.confirmed_stop != exit.previous_confirmed_stop
    ):
        return _quarantine(exit, ["CONFIRMED_STOP_MISMATCH"])
    highest = _trailing_v2_highest_close(observation)
    if highest is None:
        return held
    lifecycle = plan.exit_lifecycle
    trail = round_down_cent(chandelier_stop(
        initial_stop=plan.initial_stop,
        previous_stop=observation.confirmed_stop,
        highest_close=highest,
        entry=exit.actual_entry,
        initial_risk=exit.initial_risk,
        atr14=Decimal(lifecycle.fixed_atr14),
        atr_multiple=Decimal(lifecycle.runner_trailing_atr_multiple),
    ))
    current = replace(
        exit,
        previous_confirmed_stop=observation.confirmed_stop,
        last_observed_at=observation.observed_at,
    )
    if trail <= observation.confirmed_stop:
        # Not activated yet, or no higher close: never lowered, nothing sent.
        return PaperExitTransition(current)
    command = _sell_command(
        current,
        observation,
        PaperExitCommandKind.RAISE_RUNNER_STOP,
        observation.broker_position_quantity,
        stop_price=trail,
        protective_release=observation.confirmed_protective_quantity,
    )
    if isinstance(command, PaperExitTransition):
        return command
    return PaperExitTransition(
        replace(
            current,
            phase=PaperExitPhase.RUNNER_STOP_PENDING,
            pending_runner_stop=trail,
            pending_command_id=command.command_id,
        ),
        (command,),
    )


def _consider_runner_stop(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    if _trailing_v2(plan):
        return _consider_trailing_v2_stop(exit, plan, observation)
    if (
        observation.action_evidence is not None
        and observation.action_evidence.action is ExitEvidenceAction.BROKER_RECONCILIATION
    ):
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if not observation.regular_session_open:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if observation.highest_complete_close is None or observation.highest_complete_close_at is None:
        return _quarantine(exit, ["COMPLETE_CLOSE_MISSING"])
    if observation.highest_complete_close_at > observation.observed_at:
        return _quarantine(exit, ["COMPLETE_CLOSE_FROM_FUTURE"])
    if exit.actual_entry is None or observation.confirmed_stop is None:
        return _quarantine(exit, ["RUNNER_STOP_INPUT_MISSING"])
    if (
        exit.previous_confirmed_stop is not None
        and observation.confirmed_stop != exit.previous_confirmed_stop
    ):
        return _quarantine(exit, ["CONFIRMED_STOP_MISMATCH"])
    fixed_atr14 = Decimal(plan.exit_lifecycle.fixed_atr14)
    runner_stop = max(
        observation.confirmed_stop,
        round_down_cent(exit.actual_entry),
        round_down_cent(
            observation.highest_complete_close
            - Decimal(plan.exit_lifecycle.runner_trailing_atr_multiple) * fixed_atr14
        ),
    )
    if exit.previous_confirmed_stop is not None and runner_stop < exit.previous_confirmed_stop:
        return _quarantine(exit, ["RUNNER_STOP_DECREASED"])
    current = replace(
        exit,
        previous_confirmed_stop=observation.confirmed_stop,
        last_observed_at=observation.observed_at,
    )
    if runner_stop <= observation.confirmed_stop:
        return PaperExitTransition(replace(current, phase=PaperExitPhase.RUNNER))
    command = _sell_command(
        current,
        observation,
        PaperExitCommandKind.RAISE_RUNNER_STOP,
        observation.broker_position_quantity,
        stop_price=runner_stop,
        protective_release=observation.confirmed_protective_quantity,
    )
    if isinstance(command, PaperExitTransition):
        return command
    return PaperExitTransition(
        replace(
            current,
            phase=PaperExitPhase.RUNNER_STOP_PENDING,
            pending_runner_stop=runner_stop,
            pending_command_id=command.command_id,
        ),
        (command,),
    )


def _observe_runner_stop(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> PaperExitTransition:
    if observation.runner_stop_client_order_id == exit.pending_command_id:
        if observation.confirmed_stop != exit.pending_runner_stop:
            return _quarantine(exit, ["RUNNER_STOP_CONFIRMATION_MISMATCH"])
        confirmed = replace(
            exit,
            phase=PaperExitPhase.RUNNER,
            previous_confirmed_stop=exit.pending_runner_stop,
            pending_runner_stop=None,
            pending_command_id=None,
            last_observed_at=observation.observed_at,
        )
        return _consider_runner_stop(confirmed, plan, observation)
    if observation.runner_stop_order_terminal:
        return _quarantine(exit, ["RUNNER_STOP_TERMINAL_UNCONFIRMED"])
    if observation.confirmed_stop != exit.previous_confirmed_stop:
        return _quarantine(exit, ["RUNNER_STOP_ORDER_ID_MISMATCH"])
    return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))


def _request_full_exit(
    exit: PaperExit,
    observation: ExitObservation,
    kind: PaperExitCommandKind,
) -> PaperExitTransition:
    if not observation.regular_session_open:
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    if exit.phase is PaperExitPhase.FULL_EXIT_PENDING:
        assert exit.pending_full_exit_kind is not None
        if exit.pending_full_exit_kind is not kind:
            priorities = {
                PaperExitCommandKind.EMERGENCY_EXIT: 0,
                PaperExitCommandKind.EVENT_EXIT: 1,
                PaperExitCommandKind.TIME_EXIT: 2,
            }
            if priorities[kind] < priorities[exit.pending_full_exit_kind]:
                return PaperExitTransition(
                    replace(
                        exit,
                        pending_full_exit_kind=kind,
                        last_observed_at=observation.observed_at,
                    )
                )
        return PaperExitTransition(replace(exit, last_observed_at=observation.observed_at))
    command = _sell_command(
        exit,
        observation,
        kind,
        observation.broker_position_quantity,
        protective_release=observation.confirmed_protective_quantity,
    )
    if isinstance(command, PaperExitTransition):
        return command
    return PaperExitTransition(
        replace(
            exit,
            phase=PaperExitPhase.FULL_EXIT_PENDING,
            pending_command_id=command.command_id,
            pending_full_exit_kind=kind,
            pending_full_exit_quantity=observation.broker_position_quantity,
            last_observed_at=observation.observed_at,
        ),
        (command,),
    )


def _sell_command(
    exit: PaperExit,
    observation: ExitObservation,
    kind: PaperExitCommandKind,
    quantity: int,
    *,
    stop_price: Decimal | None = None,
    protective_release: int,
) -> PaperExitCommand | PaperExitTransition:
    if protective_release > observation.confirmed_protective_quantity:
        return _quarantine(exit, ["PROTECTIVE_RELEASE_EXCEEDS_CONFIRMED"])
    released_capacity = observation.broker_available_long_quantity + protective_release
    aggregate_after = observation.aggregate_open_sell_quantity - protective_release + quantity
    if quantity > released_capacity or aggregate_after > observation.broker_position_quantity:
        return _quarantine(exit, ["AGGREGATE_SELL_EXCEEDS_AVAILABLE_LONG"])
    return _command(
        exit,
        kind,
        quantity,
        stop_price=stop_price,
        protective_release=protective_release,
        maximum_aggregate_sell_quantity=observation.broker_position_quantity,
    )


def _command(
    exit: PaperExit,
    kind: PaperExitCommandKind,
    quantity: int,
    *,
    stop_price: Decimal | None = None,
    protective_release: int = 0,
    maximum_aggregate_sell_quantity: int,
) -> PaperExitCommand:
    price_component = "none" if stop_price is None else format(stop_price, "f")
    key = ":".join(
        (
            "paper-exit",
            exit.plan_decision_hash,
            kind.value,
            str(quantity),
            str(protective_release),
            price_component,
        )
    ) + refused_replace_key_suffix(exit, kind)
    return PaperExitCommand(
        command_id=client_order_id_for(key),
        idempotency_key=key,
        kind=kind,
        symbol=exit.symbol,
        quantity=quantity,
        reduce_only=kind is not PaperExitCommandKind.CANCEL_ENTRY_REMAINDER,
        stop_price=stop_price,
        required_protective_release_quantity=protective_release,
        maximum_aggregate_sell_quantity=maximum_aggregate_sell_quantity,
    )


def _entry_metrics(
    plan: PaperTradePlan,
    fills: tuple[EntryFillFact, ...],
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    quantity = sum(fill.quantity for fill in fills)
    if quantity <= 0:
        return None, None, None
    notional = sum((fill.price * fill.quantity for fill in fills), Decimal(0))
    actual_entry = notional / Decimal(quantity)
    initial_risk = actual_entry - plan.initial_stop
    if initial_risk <= 0:
        return None, None, None
    target = round_up_cent(actual_entry + Decimal("1.50") * initial_risk)
    return actual_entry, initial_risk, target


def _observation_codes(
    exit: PaperExit,
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> list[str]:
    codes: list[str] = []
    if (
        exit.setup_key != plan.setup_key
        or exit.plan_decision_hash != plan.decision_hash
        or exit.symbol != plan.symbol
    ):
        codes.append("EXIT_PLAN_BINDING_MISMATCH")
    if (
        observation.setup_key != exit.setup_key
        or observation.plan_decision_hash != exit.plan_decision_hash
        or observation.symbol != exit.symbol
    ):
        codes.append("EXIT_OBSERVATION_BINDING_MISMATCH")
    if observation.entry_client_order_id != exit.entry_client_order_id:
        codes.append("ENTRY_CLIENT_ORDER_ID_MISMATCH")
    timestamps: tuple[datetime | None, ...] = (
        observation.observed_at,
        observation.broker_observed_at,
    )
    if observation.action_evidence is None:
        timestamps += (observation.last_trade_at,)
    for value in timestamps:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            codes.append("NAIVE_EXIT_TIMESTAMP")
            break
    flags = (
        observation.broker_snapshot_complete,
        observation.event_snapshot_current,
        observation.market_snapshot_current,
        observation.regular_session_open,
        observation.protective_triggered_or_filled,
        observation.emergency_exit_required,
        observation.mandatory_event_exit_due,
        observation.first_reduction_order_terminal,
        observation.runner_stop_order_terminal,
        observation.full_exit_order_terminal,
    )
    if any(not isinstance(value, bool) for value in flags):
        codes.append("EXIT_OBSERVATION_FLAG_INVALID")
    if not isinstance(observation.entry_intent_status, EntryIntentStatus):
        codes.append("ENTRY_INTENT_STATUS_INVALID")
    if codes:
        return codes
    if not observation.broker_snapshot_complete:
        codes.append("BROKER_SNAPSHOT_INCOMPLETE")
    if not observation.event_snapshot_current:
        codes.append("EVENT_SNAPSHOT_STALE")
    if not observation.market_snapshot_current and observation.action_evidence is None:
        codes.append("MARKET_SNAPSHOT_STALE")
    if (
        not 0
        <= (observation.observed_at - observation.broker_observed_at).total_seconds()
        <= (_BROKER_FACT_MAX_AGE.total_seconds())
    ):
        codes.append("BROKER_SNAPSHOT_STALE")
    if observation.action_evidence is None and not (
        observation.last_trade_at is not None
        and 0
        <= (observation.observed_at - observation.last_trade_at).total_seconds()
        <= (_LAST_TRADE_MAX_AGE.total_seconds())
    ):
        codes.append("LAST_TRADE_STALE")
    if exit.last_observed_at is not None and observation.observed_at <= exit.last_observed_at:
        codes.append("NON_MONOTONIC_EXIT_OBSERVATION")
    quantities = (
        observation.broker_position_quantity,
        observation.broker_available_long_quantity,
        observation.aggregate_open_sell_quantity,
        observation.confirmed_protective_quantity,
        observation.first_reduction_filled_quantity,
    )
    quantities_valid = not any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in quantities
    )
    if not quantities_valid:
        codes.append("BROKER_QUANTITY_INVALID")
    elif observation.broker_available_long_quantity > observation.broker_position_quantity:
        codes.append("AVAILABLE_LONG_EXCEEDS_POSITION")
    elif observation.aggregate_open_sell_quantity > observation.broker_position_quantity:
        codes.append("OPEN_SELL_EXCEEDS_POSITION")
    elif (
        observation.broker_available_long_quantity + observation.aggregate_open_sell_quantity
        > observation.broker_position_quantity
    ):
        codes.append("AVAILABLE_PLUS_OPEN_SELL_EXCEEDS_POSITION")
    elif observation.confirmed_protective_quantity > observation.aggregate_open_sell_quantity:
        codes.append("CONFIRMED_PROTECTION_EXCEEDS_OPEN_SELL")
    if quantities_valid and (
        observation.broker_position_quantity > 0
        and not observation.protective_triggered_or_filled
        and not observation.emergency_exit_required
        and (
            observation.confirmed_stop is None
            or observation.confirmed_protective_quantity < observation.broker_position_quantity
        )
        and not full_exit_sell_covers_position(exit, observation)
        and not first_reduction_sell_covers_unprotected(exit, observation)
    ):
        codes.append("UNPROTECTED_POSITION")
    if observation.confirmed_stop is not None and (
        not isinstance(observation.confirmed_stop, Decimal)
        or not observation.confirmed_stop.is_finite()
        or observation.confirmed_stop <= 0
    ):
        codes.append("CONFIRMED_STOP_INVALID")
    if observation.action_evidence is None and (
        not isinstance(observation.last_trade, Decimal)
        or not observation.last_trade.is_finite()
        or observation.last_trade <= 0
    ):
        codes.append("LAST_TRADE_INVALID")
    if observation.highest_complete_close is not None and (
        not isinstance(observation.highest_complete_close, Decimal)
        or not observation.highest_complete_close.is_finite()
        or observation.highest_complete_close <= 0
    ):
        codes.append("COMPLETE_CLOSE_INVALID")
    if observation.highest_complete_close_at is not None and (
        not isinstance(observation.highest_complete_close_at, datetime)
        or observation.highest_complete_close_at.tzinfo is None
        or observation.highest_complete_close_at.utcoffset() is None
    ):
        codes.append("COMPLETE_CLOSE_TIMESTAMP_INVALID")
    if (
        isinstance(observation.holding_day, bool)
        or not isinstance(observation.holding_day, int)
        or (
            quantities_valid
            and observation.broker_position_quantity > 0
            and observation.holding_day < 1
        )
    ):
        codes.append("HOLDING_DAY_INVALID")
    codes.extend(_entry_fill_codes(plan, observation))
    return codes


def _entry_fill_codes(
    plan: PaperTradePlan,
    observation: ExitObservation,
) -> list[str]:
    codes: list[str] = []
    prior_at: datetime | None = None
    ids: set[str] = set()
    quantity = 0
    for fill in observation.entry_fills:
        if not fill.fill_id or fill.fill_id in ids:
            codes.append("ENTRY_FILL_ID_INVALID")
        ids.add(fill.fill_id)
        if (
            isinstance(fill.quantity, bool)
            or not isinstance(fill.quantity, int)
            or fill.quantity <= 0
        ):
            codes.append("ENTRY_FILL_QUANTITY_INVALID")
        else:
            quantity += fill.quantity
        if (
            not isinstance(fill.price, Decimal)
            or not fill.price.is_finite()
            or fill.price <= 0
            or fill.price > plan.maximum_entry
        ):
            codes.append("ENTRY_FILL_PRICE_INVALID")
        if (
            not isinstance(fill.filled_at, datetime)
            or fill.filled_at.tzinfo is None
            or fill.filled_at.utcoffset() is None
        ):
            codes.append("ENTRY_FILL_TIMESTAMP_INVALID")
        elif fill.filled_at > observation.broker_observed_at:
            codes.append("ENTRY_FILL_FROM_FUTURE")
        elif prior_at is not None and fill.filled_at < prior_at:
            codes.append("ENTRY_FILLS_OUT_OF_ORDER")
        prior_at = fill.filled_at
    if quantity > plan.quantity:
        codes.append("ENTRY_FILLS_EXCEED_PLAN")
    return codes


def _position_shape_codes(exit: PaperExit, observation: ExitObservation) -> list[str]:
    if exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING:
        expected = exit.frozen_entry_quantity - observation.first_reduction_filled_quantity
    elif exit.first_reduction_quantity is not None:
        expected = exit.frozen_entry_quantity - exit.first_reduction_filled_quantity
    else:
        expected = exit.frozen_entry_quantity
    if observation.broker_position_quantity != expected:
        return ["BROKER_POSITION_LIFECYCLE_MISMATCH"]
    return []


def _time_exit_due(
    observation: ExitObservation, plan: PaperTradePlan | None = None,
    exit: PaperExit | None = None,
) -> bool:
    entry = exit.actual_entry if exit is not None else None
    risk = exit.initial_risk if exit is not None else None
    if plan is not None and entry is None and observation.entry_fills:
        entry, risk, _ = _entry_metrics(plan, observation.entry_fills)
    return time_exit_due(
        policy=plan.exit_lifecycle.exit_policy if plan else "fixed-10-v1",
        holding_day=observation.holding_day, observed_at=observation.observed_at,
        entry=entry, initial_risk=risk, closes=observation.completed_closes,
        complete_at=observation.completed_closes_at,
        expected_complete_at=observation.completed_closes_expected_at,
        session_close_at=observation.session_close_at or (
            observation.action_evidence.session_close_at
            if observation.action_evidence is not None else None
        ),
    )


def _validate_plan_lifecycle(plan: PaperTradePlan) -> None:
    lifecycle = plan.exit_lifecycle
    if plan.portfolio != CHAMPION_PORTFOLIO or plan.side != "BUY_LONG":
        raise ValueError("Paper exit requires a Champion long plan.")
    contract = (
        plan_exit_contract(lifecycle.exit_policy)
        if lifecycle.exit_policy in EXECUTABLE_EXIT_POLICIES
        else None
    )
    # Each executable policy has exactly one bound contract (planning.champion
    # exit_lifecycle_for); a plan mixing fields of two policies is refused.
    expected = (
        contract is not None
        and lifecycle.initial_protection == "GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL"
        and Decimal(lifecycle.initial_stop) == plan.initial_stop
        and lifecycle.first_target_r_multiple == contract["first_target_r_multiple"]
        and lifecycle.first_reduction_fraction == contract["first_reduction_fraction"]
        and lifecycle.runner_floor == contract["runner_floor"]
        and lifecycle.runner_trailing_atr_multiple == contract["runner_trailing_atr_multiple"]
        and lifecycle.time_exit_holding_day == contract["time_exit_holding_day"]
        and lifecycle.after_hours_disabled
    )
    fixed_atr = Decimal(lifecycle.fixed_atr14)
    if not expected or not fixed_atr.is_finite() or fixed_atr <= 0:
        raise ValueError("Paper exit plan lifecycle is not Champion V1.")


def _quarantine(exit: PaperExit, codes: list[str]) -> PaperExitTransition:
    unique_codes = tuple(dict.fromkeys((*exit.discrepancy_codes, *codes)))
    return PaperExitTransition(
        replace(
            exit,
            phase=PaperExitPhase.QUARANTINED,
            discrepancy_codes=unique_codes,
        ),
        discrepancy_codes=tuple(dict.fromkeys(codes)),
    )
