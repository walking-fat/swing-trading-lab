"""Prospective, non-executable Shadow Challenger evidence.

Historical OHLC and low-write execution-starvation summaries may nominate a
frozen experiment, but only ordered observations collected after nomination
can qualify it for Paper authority.  Nothing in this module submits an order.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from swing_trading_assistant.execution.paper import (
    ActivationObservation,
    ApprovalStatus,
    EligibilityOutcome,
    ExecutionApproval,
    PaperExecution,
    PaperExecutionGates,
    PaperExecutionState,
    check_plan_eligibility,
)
from swing_trading_assistant.execution.paper_exit import (
    EntryFillFact,
    EntryIntentStatus,
    ExitObservation,
    PaperExit,
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    CURRENT_SIZING_POLICY,
    MAX_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PAIRWISE_CORRELATION,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_TECHNOLOGY_ETFS,
    PortfolioPolicyEvidence,
)
from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
from swing_trading_assistant.strategy.paper_autopilot import (
    AUTOPILOT_POLICY_VERSION,
    CORE_SYMBOL,
    SHADOW_MINIMUM_TRADES,
    ShadowComparison,
    maximum_drawdown_fraction,
    shadow_rejection_reasons,
)

SHADOW_SCHEMA_VERSION = "prospective-shadow-challenger-v1"
# v4 (T14): section 6 evidence bar and the core-only standing challenger.
SHADOW_EVALUATOR_VERSION = "trend-pullback-prospective-shadow-v4"
SHADOW_NAMESPACE = uuid.UUID("ea762b3d-dc18-4f36-beb8-ab8505e6d2bb")
MAX_OBSERVATION_GAP = timedelta(minutes=6)
MAX_CHECKPOINT_AGE = timedelta(minutes=10)
MINIMUM_CHALLENGER_TRADES = SHADOW_MINIMUM_TRADES
MINIMUM_CHALLENGER_EXIT_SESSIONS = 5
# Lifecycle versions (W-05; ledger N-01/N-02). Frozen legacy programs keep the
# 15-session semantics and hashes they were registered with; new generations
# use the long frozen lifecycle. Program-driven values replace every fixed
# 15-session check (FrozenShadowProgram.planning_window_sessions).
LEGACY_LIFECYCLE_VERSION = "prospective-shadow-v1"
GENERATION_LIFECYCLE_VERSION = "shadow-generation-v2"
LIFECYCLE_VERSIONS = frozenset((LEGACY_LIFECYCLE_VERSION, GENERATION_LIFECYCLE_VERSION))
# prospective-shadow-v1 only: 15 admission sessions out of a 30-session lookahead.
LEGACY_HOLDOUT_SESSIONS = 15
LEGACY_CALENDAR_LOOKAHEAD_SESSIONS = 30
LEGACY_MINIMUM_CALENDAR_SESSIONS = 25
# Retained name: the legacy window, read only through legacy programs.
FIXED_HOLDOUT_SESSIONS = LEGACY_HOLDOUT_SESSIONS
# shadow-generation-v2 (N-01): 1,008 admission sessions, then 62 maturation
# sessions (two entry-activation sessions plus the 60-session maximum hold);
# the sole eligibility read is at session 1,070, earlier reads are descriptive.
GENERATION_SCHEMA_VERSION = "shadow-generation-program-v2"
GENERATION_ADMISSION_SESSIONS = 1008
GENERATION_ENTRY_ACTIVATION_SESSIONS = 2
GENERATION_MAXIMUM_HOLD_SESSIONS = 60
GENERATION_MATURATION_SESSIONS = (
    GENERATION_ENTRY_ACTIVATION_SESSIONS + GENERATION_MAXIMUM_HOLD_SESSIONS
)
GENERATION_TERMINAL_SESSION_INDEX = (
    GENERATION_ADMISSION_SESSIONS + GENERATION_MATURATION_SESSIONS
)
GENERATION_DESCRIPTIVE_READ_INDEXES = (126, 252, 504, 756)
GENERATION_INITIAL_EQUITY = Decimal("100000")
GENERATION_COHORT_LABELS = ("B0", "V1", "V2", "V3")
RESEARCH_STARTING_CAPITAL = Decimal("100000")
PRODUCTION_RISK_ENVELOPE = {
    "portfolio_policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
    "per_trade_risk_fraction": str(CURRENT_SIZING_POLICY.per_trade_risk_fraction),
    "single_plan_notional_fraction": str(CURRENT_SIZING_POLICY.single_plan_notional_fraction),
    "active_or_pending_positions": MAX_ACTIVE_OR_PENDING_POSITIONS,
    "portfolio_risk_fraction": str(MAX_PORTFOLIO_PLANNED_RISK_FRACTION),
    "portfolio_notional_fraction": str(MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION),
    "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
    "technology_etfs": MAX_TECHNOLOGY_ETFS,
    "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
    "research_starting_capital": str(RESEARCH_STARTING_CAPITAL),
}


def _shadow_json_default(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def shadow_canonical_json(value: object) -> str:
    """Canonical Shadow encoding stable across PostgreSQL NUMERIC scale."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        default=_shadow_json_default,
    )


def _canonical_json(value: object) -> str:
    return shadow_canonical_json(value)


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


PRODUCTION_RISK_ENVELOPE_HASH = _hash(PRODUCTION_RISK_ENVELOPE)
PRODUCTION_PLANNING_POLICY_HASH = _hash(
    {
        "portfolio_policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
        "entry_window": "09:45_ET_THROUGH_SECOND_SESSION_15:45_ET",
        "entry_order": "BOUNDED_MARKETABLE_LIMIT",
        "exit_lifecycle": "CHAMPION_V1",
    }
)


def shadow_interval_evidence_hash(
    *,
    provider: str,
    feed: str,
    market_coverage: str,
    requested_start: datetime,
    requested_end: datetime,
    page_hashes: tuple[str, ...],
    event_hashes: tuple[str, ...],
    event_count: int,
    low_trade: Decimal,
    min_ask: Decimal,
    min_ask_at: datetime,
) -> str:
    """Bind exact paginated provider evidence for one execution interval."""
    return _hash(
        {
            "provider": provider,
            "feed": feed,
            "market_coverage": market_coverage,
            "requested_start": requested_start,
            "requested_end": requested_end,
            "page_hashes": page_hashes,
            "event_hashes": event_hashes,
            "event_count": event_count,
            "low_trade": low_trade,
            "min_ask": min_ask,
            "min_ask_at": min_ask_at,
            "complete": True,
        }
    )


def _digest(value: str, name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest.")


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


CALENDAR_COVERAGE_INSUFFICIENT = "CALENDAR_COVERAGE_INSUFFICIENT"


class ShadowNominationDeferred(RuntimeError):
    """A retryable data condition: skip Shadow nomination this cycle, fail closed."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class ShadowCohort(StrEnum):
    BASE = "BASE"
    CHALLENGER = "CHALLENGER"


class ShadowPlanState(StrEnum):
    WAITING = "WAITING"
    ENTRY_PENDING = "ENTRY_PENDING"
    CANCELED = "CANCELED"
    OPEN = "OPEN"
    REDUCED = "REDUCED"
    CLOSED = "CLOSED"
    INCOMPLETE = "INCOMPLETE"


@dataclass(frozen=True, slots=True)
class FrozenShadowProgram:
    id: uuid.UUID
    # None only for shadow-generation-v2 programs (registered by a manifest).
    hypothesis_id: uuid.UUID | None
    source_trial_id: uuid.UUID | None
    strategy_id: str
    base_strategy_version: str
    base_parameter_hash: str
    challenger_parameter_hash: str
    challenger_parameters: Mapping[str, str | int]
    risk_envelope_hash: str
    universe_release_hash: str
    market_calendar_hash: str
    planning_policy_hash: str
    historical_evidence_hash: str
    initial_checkpoint_hash: str
    initial_equity: Decimal
    initial_cash: Decimal
    initial_buying_power: Decimal
    holdout_started_on: date
    holdout_planning_ends_on: date
    frozen_at: datetime
    paper_authority: bool = False
    live_authority: bool = False
    # Lifecycle (migration 0044). Legacy programs leave the v2 fields empty.
    lifecycle_version: str = LEGACY_LIFECYCLE_VERSION
    admission_sessions: int | None = None
    maturation_sessions: int | None = None
    terminal_session_index: int | None = None
    descriptive_read_indexes: tuple[int, ...] | None = None
    frozen_calendar_hash: str | None = None
    generation_id: uuid.UUID | None = None
    cohort_label: str | None = None

    def __post_init__(self) -> None:
        if self.lifecycle_version not in LIFECYCLE_VERSIONS:
            raise ValueError("Frozen Shadow program lifecycle version is unknown.")
        if self.is_generation:
            self._validate_generation()
        elif (
            self.hypothesis_id is None
            or self.source_trial_id is None
            or self.base_parameter_hash == self.challenger_parameter_hash
            or any(
                value is not None
                for value in (
                    self.admission_sessions,
                    self.maturation_sessions,
                    self.terminal_session_index,
                    self.descriptive_read_indexes,
                    self.frozen_calendar_hash,
                    self.generation_id,
                    self.cohort_label,
                )
            )
        ):
            raise ValueError("Legacy Shadow program identity is invalid.")
        for value, name in (
            (self.base_parameter_hash, "base_parameter_hash"),
            (self.challenger_parameter_hash, "challenger_parameter_hash"),
            (self.risk_envelope_hash, "risk_envelope_hash"),
            (self.universe_release_hash, "universe_release_hash"),
            (self.market_calendar_hash, "market_calendar_hash"),
            (self.planning_policy_hash, "planning_policy_hash"),
            (self.historical_evidence_hash, "historical_evidence_hash"),
            (self.initial_checkpoint_hash, "initial_checkpoint_hash"),
        ):
            _digest(value, name)
        frozen_at = _aware(self.frozen_at, "frozen_at")
        parameters = TrendPullbackParameters.from_mapping(self.challenger_parameters)
        if (
            self.id.int == 0
            or (self.hypothesis_id is not None and self.hypothesis_id.int == 0)
            or (self.source_trial_id is not None and self.source_trial_id.int == 0)
            or not self.strategy_id
            or not self.base_strategy_version
            or parameters.parameter_hash != self.challenger_parameter_hash
            or frozen_at.date() > self.holdout_started_on
            or self.holdout_planning_ends_on < self.holdout_started_on
            or self.paper_authority
            or self.live_authority
            or self.initial_equity <= 0
            or min(self.initial_cash, self.initial_buying_power) < 0
            or any(
                not value.is_finite()
                for value in (
                    self.initial_equity,
                    self.initial_cash,
                    self.initial_buying_power,
                )
            )
        ):
            raise ValueError("Frozen Shadow program identity or authority is invalid.")

    def _validate_generation(self) -> None:
        if self.frozen_calendar_hash is not None:
            _digest(self.frozen_calendar_hash, "frozen_calendar_hash")
        if (
            self.hypothesis_id is not None
            or self.source_trial_id is not None
            or self.admission_sessions != GENERATION_ADMISSION_SESSIONS
            or self.maturation_sessions != GENERATION_MATURATION_SESSIONS
            or self.terminal_session_index != GENERATION_TERMINAL_SESSION_INDEX
            or self.descriptive_read_indexes != GENERATION_DESCRIPTIVE_READ_INDEXES
            or self.frozen_calendar_hash is None
            or self.frozen_calendar_hash != self.market_calendar_hash
            or self.generation_id is None
            or self.generation_id.int == 0
            or self.cohort_label not in GENERATION_COHORT_LABELS
            or self.initial_equity != GENERATION_INITIAL_EQUITY
            or self.initial_cash != GENERATION_INITIAL_EQUITY
            or self.initial_buying_power != GENERATION_INITIAL_EQUITY
        ):
            raise ValueError("Shadow generation program identity is invalid.")

    @property
    def is_generation(self) -> bool:
        return self.lifecycle_version == GENERATION_LIFECYCLE_VERSION

    @property
    def planning_window_sessions(self) -> int:
        """Admission sessions this program plans for (its own frozen value)."""
        if self.is_generation:
            assert self.admission_sessions is not None
            return self.admission_sessions
        return LEGACY_HOLDOUT_SESSIONS

    @property
    def cohorts(self) -> tuple[ShadowCohort, ...]:
        """Legacy programs pair BASE with CHALLENGER; a generation program runs
        only its own parameter set (CHALLENGER) and B0 is a separate program."""
        if self.is_generation:
            return (ShadowCohort.CHALLENGER,)
        return (ShadowCohort.BASE, ShadowCohort.CHALLENGER)

    @property
    def program_hash(self) -> str:
        if self.is_generation:
            return _hash(
                {
                    "schema_version": GENERATION_SCHEMA_VERSION,
                    "lifecycle_version": self.lifecycle_version,
                    "generation_id": str(self.generation_id),
                    "cohort_label": self.cohort_label,
                    "strategy_id": self.strategy_id,
                    "base_strategy_version": self.base_strategy_version,
                    "base_parameter_hash": self.base_parameter_hash,
                    "challenger_parameter_hash": self.challenger_parameter_hash,
                    "challenger_parameters": dict(self.challenger_parameters),
                    "risk_envelope_hash": self.risk_envelope_hash,
                    "universe_release_hash": self.universe_release_hash,
                    "market_calendar_hash": self.market_calendar_hash,
                    "frozen_calendar_hash": self.frozen_calendar_hash,
                    "planning_policy_hash": self.planning_policy_hash,
                    "historical_evidence_hash": self.historical_evidence_hash,
                    "initial_checkpoint_hash": self.initial_checkpoint_hash,
                    "initial_equity": self.initial_equity,
                    "initial_cash": self.initial_cash,
                    "initial_buying_power": self.initial_buying_power,
                    "holdout_started_on": self.holdout_started_on,
                    "holdout_planning_ends_on": self.holdout_planning_ends_on,
                    "admission_sessions": self.admission_sessions,
                    "maturation_sessions": self.maturation_sessions,
                    "terminal_session_index": self.terminal_session_index,
                    "descriptive_read_indexes": self.descriptive_read_indexes,
                    "frozen_at": self.frozen_at,
                    "paper_authority": False,
                    "live_authority": False,
                }
            )
        # Legacy: the exact v1 payload, so every frozen program hash recomputes.
        return _hash(
            {
                "schema_version": SHADOW_SCHEMA_VERSION,
                "hypothesis_id": str(self.hypothesis_id),
                "source_trial_id": str(self.source_trial_id),
                "strategy_id": self.strategy_id,
                "base_strategy_version": self.base_strategy_version,
                "base_parameter_hash": self.base_parameter_hash,
                "challenger_parameter_hash": self.challenger_parameter_hash,
                "challenger_parameters": dict(self.challenger_parameters),
                "risk_envelope_hash": self.risk_envelope_hash,
                "universe_release_hash": self.universe_release_hash,
                "market_calendar_hash": self.market_calendar_hash,
                "planning_policy_hash": self.planning_policy_hash,
                "historical_evidence_hash": self.historical_evidence_hash,
                "initial_checkpoint_hash": self.initial_checkpoint_hash,
                "initial_equity": self.initial_equity,
                "initial_cash": self.initial_cash,
                "initial_buying_power": self.initial_buying_power,
                "holdout_started_on": self.holdout_started_on,
                "holdout_planning_ends_on": self.holdout_planning_ends_on,
                "frozen_at": self.frozen_at,
                "paper_authority": False,
                "live_authority": False,
            }
        )


@dataclass(frozen=True, slots=True)
class ShadowNomination:
    hypothesis_id: uuid.UUID
    source_trial_id: uuid.UUID
    strategy_id: str
    active_strategy_version: str
    active_parameter_hash: str
    challenger_parameters: Mapping[str, object]
    source_evaluator_version: str
    source_status: str
    source_complete: bool
    source_promotable: bool
    source_reason_codes: tuple[str, ...]
    source_metrics: Mapping[str, object]
    risk_envelope_hash: str
    universe_release_hash: str
    market_calendar_hash: str
    planning_policy_hash: str
    historical_evidence_hash: str
    initial_checkpoint_hash: str
    initial_equity: Decimal
    initial_cash: Decimal
    initial_buying_power: Decimal
    next_market_session: date
    holdout_planning_ends_on: date
    frozen_at: datetime


SHADOW_NOMINATION_EVALUATORS = frozenset(
    {"trend-pullback-daily-replay-v4", "trend-pullback-governance-v5"}
)
_NON_PROMOTABLE_REPLAY_MODES = {
    "EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE": "EXECUTION_DIAGNOSTIC_REPLAY",
    "EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE": "EARLY_DIAGNOSTIC_REPLAY",
    "BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE": "BOUNDED_RESEARCH_REPLAY",
}


# Daily replay cannot score conditional-hold exits (intraday event facts);
# prospective Shadow runs the Challenger's own exit policy, so these trials
# are nominated for prospective scoring instead of being dead-ended.
PROSPECTIVE_VALIDATION_CODES = frozenset(
    {"CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED"}
)


def shadow_nominable_reasons(
    evaluator_version: str, reason_codes: tuple[str, ...], evidence_mode: object
) -> bool:
    """A trial may seed Shadow only when evidence volume, not quality, blocked it.

    Allowed blockers: INSUFFICIENT_* sample/coverage codes, the one
    non-promotable diagnostic/research replay code matching its evidence mode,
    and exit-policy codes that only prospective Shadow can validate.
    Any performance or integrity failure (anything else) keeps it out of Shadow.
    """
    if evaluator_version not in SHADOW_NOMINATION_EVALUATORS or not reason_codes:
        return False
    modes = [_NON_PROMOTABLE_REPLAY_MODES[code] for code in reason_codes
             if code in _NON_PROMOTABLE_REPLAY_MODES]
    if len(modes) != 1 or modes[0] != evidence_mode:
        return False
    return all(
        code.startswith("INSUFFICIENT_")
        or code in _NON_PROMOTABLE_REPLAY_MODES
        or code in PROSPECTIVE_VALIDATION_CODES
        for code in reason_codes
    )


def nominate_shadow_program(source: ShadowNomination) -> FrozenShadowProgram:
    """Freeze a replay-qualified-except-for-evidence-volume trial for prospective Shadow."""
    parameters = TrendPullbackParameters.from_mapping(source.challenger_parameters)
    decision = source.source_metrics.get("decision")
    governance = source.source_metrics.get("governance")
    if not isinstance(decision, Mapping) or not isinstance(governance, Mapping):
        raise ValueError("Shadow nomination trial evidence is malformed.")
    if (
        not shadow_nominable_reasons(
            source.source_evaluator_version,
            source.source_reason_codes,
            governance.get("evidence_mode"),
        )
        or source.source_status != "INCOMPLETE"
        or not source.source_complete
        or source.source_promotable
        or decision.get("status") != "INCOMPLETE"
        or decision.get("promotable") is not False
        or tuple(decision.get("reason_codes", ())) != source.source_reason_codes
        or source.source_metrics.get("base_parameter_hash") != source.active_parameter_hash
        or source.source_metrics.get("challenger_parameter_hash") != parameters.parameter_hash
    ):
        raise ValueError(
            "Historical evidence may nominate Shadow only when evidence volume is its sole gap."
        )
    identifier = shadow_program_id(
        hypothesis_id=source.hypothesis_id, source_trial_id=source.source_trial_id
    )
    return FrozenShadowProgram(
        id=identifier,
        hypothesis_id=source.hypothesis_id,
        source_trial_id=source.source_trial_id,
        strategy_id=source.strategy_id,
        base_strategy_version=source.active_strategy_version,
        base_parameter_hash=source.active_parameter_hash,
        challenger_parameter_hash=parameters.parameter_hash,
        challenger_parameters=parameters.as_json_value(),
        risk_envelope_hash=source.risk_envelope_hash,
        universe_release_hash=source.universe_release_hash,
        market_calendar_hash=source.market_calendar_hash,
        planning_policy_hash=source.planning_policy_hash,
        historical_evidence_hash=source.historical_evidence_hash,
        initial_checkpoint_hash=source.initial_checkpoint_hash,
        initial_equity=source.initial_equity,
        initial_cash=source.initial_cash,
        initial_buying_power=source.initial_buying_power,
        holdout_started_on=source.next_market_session,
        holdout_planning_ends_on=source.holdout_planning_ends_on,
        frozen_at=source.frozen_at,
    )


@dataclass(frozen=True, slots=True)
class ShadowPlan:
    id: uuid.UUID
    program: FrozenShadowProgram
    cohort: ShadowCohort
    parameter_hash: str
    signal_session: date
    paper_plan: PaperTradePlan
    source_evaluation_id: uuid.UUID
    source_evaluation_hash: str
    universe_release_hash: str
    market_calendar_hash: str
    planning_policy_hash: str
    portfolio_policy_evidence: PortfolioPolicyEvidence
    selection_rank: int
    paper_authority: bool = False
    live_authority: bool = False

    def __post_init__(self) -> None:
        _digest(self.parameter_hash, "parameter_hash")
        for value, name in (
            (self.source_evaluation_hash, "source_evaluation_hash"),
            (self.universe_release_hash, "universe_release_hash"),
            (self.market_calendar_hash, "market_calendar_hash"),
            (self.planning_policy_hash, "planning_policy_hash"),
        ):
            _digest(value, name)
        expected = (
            self.program.base_parameter_hash
            if self.cohort is ShadowCohort.BASE
            else self.program.challenger_parameter_hash
        )
        if (
            self.id.int == 0
            or self.source_evaluation_id.int == 0
            or self.parameter_hash != expected
            or self.paper_plan.strategy_id != self.program.strategy_id
            or self.paper_plan.valid_from <= self.program.frozen_at
            or self.signal_session < self.program.holdout_started_on
            or self.signal_session >= self.paper_plan.valid_from.date()
            or self.paper_authority
            or self.live_authority
            or self.market_calendar_hash != self.program.market_calendar_hash
            or self.planning_policy_hash != self.program.planning_policy_hash
            or self.portfolio_policy_evidence.symbol != self.paper_plan.symbol
            or self.selection_rank <= 0
            or self.cohort not in self.program.cohorts
        ):
            raise ValueError("Shadow plan identity, holdout, or authority is invalid.")


@dataclass(frozen=True, slots=True)
class ShadowEvaluation:
    id: uuid.UUID
    program_id: uuid.UUID
    cohort: ShadowCohort
    instrument_id: uuid.UUID
    symbol: str
    signal_session: date
    parameter_hash: str
    input_hash: str
    decision_hash: str
    status: str
    decision_snapshot: Mapping[str, object]
    source_bar_hashes: tuple[str, ...]
    universe_release_hash: str
    market_calendar_hash: str
    paper_authority: bool = False
    live_authority: bool = False

    def __post_init__(self) -> None:
        for value, name in (
            (self.parameter_hash, "parameter_hash"),
            (self.input_hash, "input_hash"),
            (self.decision_hash, "decision_hash"),
            (self.universe_release_hash, "universe_release_hash"),
            (self.market_calendar_hash, "market_calendar_hash"),
            *((value, "source_bar_hash") for value in self.source_bar_hashes),
        ):
            _digest(value, name)
        if (
            self.id.int == 0
            or self.program_id.int == 0
            or self.instrument_id.int == 0
            or not self.symbol
            or self.symbol != self.symbol.strip().upper()
            or self.status not in {"ACCEPTED", "REJECTED", "CAPACITY_SKIPPED", "QUARANTINED"}
            or not self.source_bar_hashes
            or self.paper_authority
            or self.live_authority
        ):
            raise ValueError("Shadow evaluation identity or authority is invalid.")


@dataclass(frozen=True, slots=True)
class ShadowPlanningRun:
    id: uuid.UUID
    program_id: uuid.UUID
    cohort: ShadowCohort
    signal_session: date
    universe_release_hash: str
    market_calendar_hash: str
    planning_policy_hash: str
    starting_ledger_hash: str
    starting_ledger_snapshot: Mapping[str, object]
    sensor_bar_hashes: Mapping[str, tuple[str, ...]]
    expected_symbols: tuple[str, ...]
    evaluation_hashes: tuple[str, ...]
    selected_plan_hashes: tuple[str, ...]
    complete: bool = True
    paper_authority: bool = False
    live_authority: bool = False

    def __post_init__(self) -> None:
        for value, name in (
            (self.universe_release_hash, "universe_release_hash"),
            (self.market_calendar_hash, "market_calendar_hash"),
            (self.planning_policy_hash, "planning_policy_hash"),
            (self.starting_ledger_hash, "starting_ledger_hash"),
            *((value, "evaluation_hash") for value in self.evaluation_hashes),
            *((value, "selected_plan_hash") for value in self.selected_plan_hashes),
            *(
                (value, "sensor_bar_hash")
                for hashes in self.sensor_bar_hashes.values()
                for value in hashes
            ),
        ):
            _digest(value, name)
        if (
            self.id.int == 0
            or self.program_id.int == 0
            or not self.complete
            or self.paper_authority
            or self.live_authority
            or not self.expected_symbols
            or tuple(sorted(set(self.expected_symbols))) != self.expected_symbols
            or len(self.evaluation_hashes) != len(self.expected_symbols)
            or len(set(self.evaluation_hashes)) != len(self.evaluation_hashes)
            or len(set(self.selected_plan_hashes)) != len(self.selected_plan_hashes)
            or _hash(self.starting_ledger_snapshot) != self.starting_ledger_hash
            or set(self.sensor_bar_hashes) != {"SPY", "QQQ", "XLK"}
            or any(len(self.sensor_bar_hashes[symbol]) != 252 for symbol in ("SPY", "QQQ", "XLK"))
        ):
            raise ValueError("Shadow planning-run manifest is incomplete or malformed.")

    @property
    def run_hash(self) -> str:
        return _hash(asdict(self))


@dataclass(frozen=True, slots=True)
class ShadowPlanningCommitments:
    program_id: uuid.UUID
    cohort: ShadowCohort
    as_of_session: date
    active_plan_ids: tuple[uuid.UUID, ...]
    active_plan_count: int
    committed_risk: Decimal
    committed_notional: Decimal
    equity: Decimal
    available_cash: Decimal
    available_buying_power: Decimal
    policy_evidence: tuple[PortfolioPolicyEvidence, ...]
    ledger_snapshot: Mapping[str, object]
    ledger_hash: str

    def __post_init__(self) -> None:
        _digest(self.ledger_hash, "ledger_hash")
        if (
            self.active_plan_count != len(self.active_plan_ids)
            or len(set(self.active_plan_ids)) != len(self.active_plan_ids)
            or len(self.policy_evidence) != self.active_plan_count
            or self.equity <= 0
            or _hash(self.ledger_snapshot) != self.ledger_hash
            or min(
                self.committed_risk,
                self.committed_notional,
                self.available_cash,
                self.available_buying_power,
            )
            < 0
        ):
            raise ValueError("Shadow planning commitment ledger is invalid.")


@dataclass(frozen=True, slots=True)
class ShadowCycleObservation:
    shadow_plan_id: uuid.UUID
    program_hash: str
    cohort: ShadowCohort
    parameter_hash: str
    plan_decision_hash: str
    sequence: int
    market_session: date
    regular_window_started_at: datetime
    regular_window_ended_at: datetime
    evidence_cutoff_at: datetime
    received_at: datetime
    activation: ActivationObservation
    gates: PaperExecutionGates
    worker_healthy: bool
    broker_healthy: bool
    reconciliation_healthy: bool
    checkpoint_hash: str
    event_snapshot_source_at: datetime | None = None
    event_snapshot_hash: str | None = None
    interval_started_at: datetime | None = None
    interval_ended_at: datetime | None = None
    interval_low_trade: Decimal | None = None
    interval_min_ask: Decimal | None = None
    interval_min_ask_at: datetime | None = None
    interval_provider: str | None = None
    interval_feed: str | None = None
    interval_market_coverage: str | None = None
    interval_page_hashes: tuple[str, ...] = ()
    interval_event_hashes: tuple[str, ...] = ()
    interval_event_count: int = 0
    interval_evidence_hash: str | None = None
    interval_complete: bool = False
    previous_observation_hash: str | None = None
    completed_closes: tuple[Decimal, ...] = ()
    completed_closes_at: datetime | None = None
    completed_closes_expected_at: datetime | None = None
    completed_close_source_hashes: tuple[str, ...] = ()
    completed_close_source_times: tuple[datetime, ...] = ()

    def __post_init__(self) -> None:
        received_at = _aware(self.received_at, "received_at")
        evidence_cutoff_at = _aware(self.evidence_cutoff_at, "evidence_cutoff_at")
        regular_start = _aware(self.regular_window_started_at, "regular_window_started_at")
        regular_end = _aware(self.regular_window_ended_at, "regular_window_ended_at")
        _digest(self.checkpoint_hash, "checkpoint_hash")
        _digest(self.program_hash, "program_hash")
        _digest(self.parameter_hash, "parameter_hash")
        _digest(self.plan_decision_hash, "plan_decision_hash")
        if (self.event_snapshot_source_at is None) != (self.event_snapshot_hash is None):
            raise ValueError("Shadow event source identity is incomplete.")
        if self.event_snapshot_source_at is not None:
            source_at = _aware(self.event_snapshot_source_at, "event_snapshot_source_at")
            assert self.event_snapshot_hash is not None
            _digest(self.event_snapshot_hash, "event_snapshot_hash")
            if source_at > evidence_cutoff_at:
                raise ValueError("Shadow event source cannot look ahead.")
        if self.completed_closes_expected_at is not None:
            expected = _aware(self.completed_closes_expected_at, "completed_closes_expected_at")
            if expected >= evidence_cutoff_at:
                raise ValueError("Shadow completed closes cannot look ahead.")
        if self.completed_closes:
            if (
                len(self.completed_closes) != 6
                or len(self.completed_close_source_hashes) != 6
                or len(self.completed_close_source_times) != 6
                or self.completed_closes_at is None
                or self.completed_closes_at != self.completed_closes_expected_at
                or any(not value.is_finite() or value <= 0 for value in self.completed_closes)
            ):
                raise ValueError("Shadow completed close evidence is incomplete.")
            for digest in self.completed_close_source_hashes:
                _digest(digest, "completed_close_source_hash")
            for source_at in self.completed_close_source_times:
                if _aware(source_at, "completed_close_source_time") > evidence_cutoff_at:
                    raise ValueError("Shadow completed close source cannot look ahead.")
        elif (
            self.completed_closes_at is not None or self.completed_close_source_hashes
            or self.completed_close_source_times
        ):
            raise ValueError("Shadow completed close identity requires prices.")
        if self.sequence <= 0:
            raise ValueError("Shadow observation sequence must be positive.")
        if self.sequence == 1 and self.previous_observation_hash is not None:
            raise ValueError("First Shadow observation cannot have a predecessor.")
        if self.sequence > 1:
            if self.previous_observation_hash is None:
                raise ValueError("Later Shadow observations require a predecessor hash.")
            _digest(self.previous_observation_hash, "previous_observation_hash")
        if self.activation.observed_at > evidence_cutoff_at or evidence_cutoff_at > received_at:
            raise ValueError("Provider observation cannot arrive before it was observed.")
        interval_values = (
            self.interval_started_at,
            self.interval_ended_at,
            self.interval_low_trade,
            self.interval_min_ask,
            self.interval_min_ask_at,
            self.interval_provider,
            self.interval_feed,
            self.interval_market_coverage,
            self.interval_evidence_hash,
        )
        if any(value is not None for value in interval_values):
            if any(value is None for value in interval_values) or not self.interval_complete:
                raise ValueError("Shadow interval execution evidence is incomplete.")
            assert self.interval_started_at is not None
            assert self.interval_ended_at is not None
            assert self.interval_low_trade is not None
            assert self.interval_min_ask is not None
            assert self.interval_min_ask_at is not None
            assert self.interval_provider is not None
            assert self.interval_feed is not None
            assert self.interval_market_coverage is not None
            assert self.interval_evidence_hash is not None
            started = _aware(self.interval_started_at, "interval_started_at")
            ended = _aware(self.interval_ended_at, "interval_ended_at")
            ask_at = _aware(self.interval_min_ask_at, "interval_min_ask_at")
            _digest(self.interval_evidence_hash, "interval_evidence_hash")
            for source_hash in (*self.interval_page_hashes, *self.interval_event_hashes):
                _digest(source_hash, "interval_source_hash")
            if (
                started >= ended
                or not started <= self.activation.last_trade_at <= ended
                or not started <= ask_at <= ended
                or self.interval_low_trade <= 0
                or self.interval_min_ask <= 0
                or self.interval_market_coverage
                not in {"IEX", "CONSOLIDATED", "CONSOLIDATED_MINUTE"}
                or not self.interval_provider
                or not self.interval_feed
                or not self.interval_page_hashes
                or not self.interval_event_hashes
                or not 0 < len(self.interval_page_hashes) <= 48
                or not 0 < len(self.interval_event_hashes) <= 48
                or self.interval_event_count < len(self.interval_event_hashes)
                or self.interval_evidence_hash
                != shadow_interval_evidence_hash(
                    provider=self.interval_provider,
                    feed=self.interval_feed,
                    market_coverage=self.interval_market_coverage,
                    requested_start=self.interval_started_at,
                    requested_end=self.interval_ended_at,
                    page_hashes=self.interval_page_hashes,
                    event_hashes=self.interval_event_hashes,
                    event_count=self.interval_event_count,
                    low_trade=self.interval_low_trade,
                    min_ask=self.interval_min_ask,
                    min_ask_at=self.interval_min_ask_at,
                )
            ):
                raise ValueError("Shadow interval execution evidence is invalid.")
        elif (
            self.interval_complete
            or self.interval_page_hashes
            or self.interval_event_hashes
            or self.interval_event_count
        ):
            raise ValueError("Shadow interval cannot be complete without evidence.")
        if (
            regular_start >= regular_end
            or not regular_start <= evidence_cutoff_at <= regular_end
            or self.market_session != evidence_cutoff_at.date()
            or not self.activation.regular_session_open
        ):
            raise ValueError("Shadow evidence is restricted to its regular trading window.")

    @property
    def completed_close_evidence(self) -> dict[str, object]:
        # Omit absent evidence to preserve frozen legacy observation hashes.
        if self.completed_closes_expected_at is None:
            return {}
        return {
            "completed_closes": self.completed_closes,
            "completed_closes_at": self.completed_closes_at,
            "completed_closes_expected_at": self.completed_closes_expected_at,
            "completed_close_source_hashes": self.completed_close_source_hashes,
            "completed_close_source_times": self.completed_close_source_times,
        }

    @property
    def observation_hash(self) -> str:
        return _hash(
            {
                "schema_version": SHADOW_SCHEMA_VERSION,
                **self.completed_close_evidence,
                "shadow_plan_id": str(self.shadow_plan_id),
                "program_hash": self.program_hash,
                "cohort": self.cohort.value,
                "parameter_hash": self.parameter_hash,
                "plan_decision_hash": self.plan_decision_hash,
                "sequence": self.sequence,
                "market_session": self.market_session,
                "regular_window_started_at": self.regular_window_started_at,
                "regular_window_ended_at": self.regular_window_ended_at,
                "previous_observation_hash": self.previous_observation_hash,
                "evidence_cutoff_at": self.evidence_cutoff_at,
                "received_at": self.received_at,
                "activation": asdict(self.activation),
                "gates": asdict(self.gates),
                "health": {
                    "worker": self.worker_healthy,
                    "broker": self.broker_healthy,
                    "reconciliation": self.reconciliation_healthy,
                },
                "checkpoint_hash": self.checkpoint_hash,
                "event_snapshot_source_at": self.event_snapshot_source_at,
                "event_snapshot_hash": self.event_snapshot_hash,
                "interval": {
                    "started_at": self.interval_started_at,
                    "ended_at": self.interval_ended_at,
                    "low_trade": self.interval_low_trade,
                    "min_ask": self.interval_min_ask,
                    "min_ask_at": self.interval_min_ask_at,
                    "provider": self.interval_provider,
                    "feed": self.interval_feed,
                    "market_coverage": self.interval_market_coverage,
                    "page_hashes": self.interval_page_hashes,
                    "event_hashes": self.interval_event_hashes,
                    "event_count": self.interval_event_count,
                    "evidence_hash": self.interval_evidence_hash,
                    "complete": self.interval_complete,
                },
            }
        )


@dataclass(frozen=True, slots=True)
class ShadowRawCycleFacts:
    market_session: date
    regular_window_started_at: datetime
    regular_window_ended_at: datetime
    evidence_cutoff_at: datetime
    received_at: datetime
    activation: ActivationObservation
    gates: PaperExecutionGates
    worker_healthy: bool
    broker_healthy: bool
    reconciliation_healthy: bool
    checkpoint_hash: str
    event_snapshot_current: bool
    mandatory_event_exit_due: bool
    event_snapshot_source_at: datetime | None = None
    event_snapshot_hash: str | None = None
    interval_started_at: datetime | None = None
    interval_ended_at: datetime | None = None
    interval_low_trade: Decimal | None = None
    interval_min_ask: Decimal | None = None
    interval_min_ask_at: datetime | None = None
    interval_provider: str | None = None
    interval_feed: str | None = None
    interval_market_coverage: str | None = None
    interval_page_hashes: tuple[str, ...] = ()
    interval_event_hashes: tuple[str, ...] = ()
    interval_event_count: int = 0
    interval_evidence_hash: str | None = None
    interval_complete: bool = False

    def __post_init__(self) -> None:
        _aware(self.received_at, "received_at")
        _aware(self.evidence_cutoff_at, "evidence_cutoff_at")
        _aware(self.regular_window_started_at, "regular_window_started_at")
        _aware(self.regular_window_ended_at, "regular_window_ended_at")
        _digest(self.checkpoint_hash, "checkpoint_hash")
        if (self.event_snapshot_source_at is None) != (self.event_snapshot_hash is None):
            raise ValueError("Shadow event snapshot source identity is incomplete.")
        if self.event_snapshot_source_at is not None:
            source_at = _aware(self.event_snapshot_source_at, "event_snapshot_source_at")
            assert self.event_snapshot_hash is not None
            _digest(self.event_snapshot_hash, "event_snapshot_hash")
            if source_at > self.evidence_cutoff_at:
                raise ValueError("Shadow event snapshot cannot look ahead.")

    @property
    def fact_hash(self) -> str:
        """Stable retry identity; repository additionally binds this to one plan."""
        return _hash(asdict(self))


@dataclass(frozen=True, slots=True)
class ShadowPendingSettlement:
    id: uuid.UUID
    plan_id: uuid.UUID
    sequence: int
    previous_raw_cycle_hash: str | None
    raw_cycle_hash: str
    facts: ShadowRawCycleFacts

    def __post_init__(self) -> None:
        if self.id.int == 0 or self.plan_id.int == 0 or self.sequence <= 0:
            raise ValueError("Shadow pending settlement identity is invalid.")
        _digest(self.raw_cycle_hash, "raw_cycle_hash")
        if self.sequence == 1 and self.previous_raw_cycle_hash is not None:
            raise ValueError("First raw Shadow cycle cannot have a predecessor.")
        if self.sequence > 1:
            if self.previous_raw_cycle_hash is None:
                raise ValueError("Later raw Shadow cycles require a predecessor.")
            _digest(self.previous_raw_cycle_hash, "previous_raw_cycle_hash")
        if self.facts.interval_complete:
            raise ValueError("Pending Shadow cycle must not contain future interval facts.")


@dataclass(frozen=True, slots=True)
class ShadowIntervalSettlementFacts:
    settled_at: datetime
    interval_started_at: datetime
    interval_ended_at: datetime
    interval_low_trade: Decimal
    interval_min_ask: Decimal
    interval_min_ask_at: datetime
    interval_provider: str
    interval_feed: str
    interval_market_coverage: str
    interval_page_hashes: tuple[str, ...]
    interval_event_hashes: tuple[str, ...]
    interval_event_count: int
    interval_evidence_hash: str

    def __post_init__(self) -> None:
        settled = _aware(self.settled_at, "settled_at")
        started = _aware(self.interval_started_at, "interval_started_at")
        ended = _aware(self.interval_ended_at, "interval_ended_at")
        ask_at = _aware(self.interval_min_ask_at, "interval_min_ask_at")
        _digest(self.interval_evidence_hash, "interval_evidence_hash")
        for digest in (*self.interval_page_hashes, *self.interval_event_hashes):
            _digest(digest, "interval source hash")
        if (
            started >= ended
            or ended > settled
            or not started <= ask_at <= ended
            or self.interval_low_trade <= 0
            or self.interval_min_ask <= 0
            or self.interval_market_coverage not in {"CONSOLIDATED", "CONSOLIDATED_MINUTE"}
            or not self.interval_provider
            or not self.interval_feed
            or not self.interval_page_hashes
            or not self.interval_event_hashes
            or not 0 < len(self.interval_page_hashes) <= 48
            or not 0 < len(self.interval_event_hashes) <= 48
            or self.interval_event_count < len(self.interval_event_hashes)
            or self.interval_evidence_hash
            != shadow_interval_evidence_hash(
                provider=self.interval_provider,
                feed=self.interval_feed,
                market_coverage=self.interval_market_coverage,
                requested_start=self.interval_started_at,
                requested_end=self.interval_ended_at,
                page_hashes=self.interval_page_hashes,
                event_hashes=self.interval_event_hashes,
                event_count=self.interval_event_count,
                low_trade=self.interval_low_trade,
                min_ask=self.interval_min_ask,
                min_ask_at=self.interval_min_ask_at,
            )
        ):
            raise ValueError("Shadow interval settlement evidence is invalid.")


def capture_shadow_cycle_observation(
    *,
    plan: ShadowObservationPlan,
    sequence: int,
    market_session: date,
    regular_window_started_at: datetime,
    regular_window_ended_at: datetime,
    evidence_cutoff_at: datetime,
    received_at: datetime,
    activation: ActivationObservation,
    gates: PaperExecutionGates,
    worker_healthy: bool,
    broker_healthy: bool,
    reconciliation_healthy: bool,
    checkpoint_hash: str,
    previous_observation_hash: str | None,
    event_snapshot_source_at: datetime | None = None,
    event_snapshot_hash: str | None = None,
    lifecycle_state: ShadowPlanState = ShadowPlanState.WAITING,
    interval_started_at: datetime | None = None,
    interval_ended_at: datetime | None = None,
    interval_low_trade: Decimal | None = None,
    interval_min_ask: Decimal | None = None,
    interval_min_ask_at: datetime | None = None,
    interval_provider: str | None = None,
    interval_feed: str | None = None,
    interval_market_coverage: str | None = None,
    interval_page_hashes: tuple[str, ...] = (),
    interval_event_hashes: tuple[str, ...] = (),
    interval_event_count: int = 0,
    interval_evidence_hash: str | None = None,
    interval_complete: bool = False,
    completed_closes: tuple[Decimal, ...] = (),
    completed_closes_at: datetime | None = None,
    completed_closes_expected_at: datetime | None = None,
    completed_close_source_hashes: tuple[str, ...] = (),
    completed_close_source_times: tuple[datetime, ...] = (),
) -> ShadowCycleObservation | None:
    """Return no row outside the exact plan-window/regular-session intersection."""
    received = _aware(received_at, "received_at")
    evidence_cutoff = _aware(evidence_cutoff_at, "evidence_cutoff_at")
    regular_start = _aware(regular_window_started_at, "regular_window_started_at")
    regular_end = _aware(regular_window_ended_at, "regular_window_ended_at")
    if lifecycle_state in {ShadowPlanState.OPEN, ShadowPlanState.REDUCED}:
        start, end = regular_start, regular_end
    else:
        start = max(regular_start, plan.paper_plan.valid_from)
        end = min(regular_end, plan.paper_plan.expires_at)
    if (
        start >= end
        or evidence_cutoff < start
        or evidence_cutoff > end
        or received < evidence_cutoff
        or not activation.regular_session_open
    ):
        return None
    return ShadowCycleObservation(
        shadow_plan_id=plan.id,
        program_hash=plan.program.program_hash,
        cohort=plan.cohort,
        parameter_hash=plan.parameter_hash,
        plan_decision_hash=plan.paper_plan.decision_hash,
        sequence=sequence,
        market_session=market_session,
        regular_window_started_at=start,
        regular_window_ended_at=end,
        evidence_cutoff_at=evidence_cutoff,
        received_at=received,
        activation=activation,
        gates=gates,
        worker_healthy=worker_healthy,
        broker_healthy=broker_healthy,
        reconciliation_healthy=reconciliation_healthy,
        checkpoint_hash=checkpoint_hash,
        event_snapshot_source_at=event_snapshot_source_at,
        event_snapshot_hash=event_snapshot_hash,
        interval_started_at=interval_started_at,
        interval_ended_at=interval_ended_at,
        interval_low_trade=interval_low_trade,
        interval_min_ask=interval_min_ask,
        interval_min_ask_at=interval_min_ask_at,
        interval_provider=interval_provider,
        interval_feed=interval_feed,
        interval_market_coverage=interval_market_coverage,
        interval_page_hashes=interval_page_hashes,
        interval_event_hashes=interval_event_hashes,
        interval_event_count=interval_event_count,
        interval_evidence_hash=interval_evidence_hash,
        interval_complete=interval_complete,
        previous_observation_hash=previous_observation_hash,
        completed_closes=completed_closes,
        completed_closes_at=completed_closes_at,
        completed_closes_expected_at=completed_closes_expected_at,
        completed_close_source_hashes=completed_close_source_hashes,
        completed_close_source_times=completed_close_source_times,
    )


@dataclass(frozen=True, slots=True)
class ShadowLifecycle:
    state: ShadowPlanState = ShadowPlanState.WAITING
    last_sequence: int = 0
    last_observation_hash: str | None = None
    last_received_at: datetime | None = None
    last_evidence_cutoff_at: datetime | None = None
    last_provider_trade_at: datetime | None = None
    entry_decided_at: datetime | None = None
    entry_at: datetime | None = None
    entry_price: Decimal | None = None
    quantity: int = 0
    remaining_quantity: int = 0
    first_target: Decimal | None = None
    highest_complete_close: Decimal | None = None
    exit_state: PaperExit | None = None
    synthetic_position_quantity: int = 0
    confirmed_stop: Decimal | None = None
    pending_exit_command: PaperExitCommand | None = None
    protective_exit_pending: bool = False
    realized_pnl: Decimal = Decimal("0")
    maximum_drawdown_r: Decimal = Decimal("0")
    realized_r: Decimal | None = None
    gross_return: Decimal | None = None
    exit_at: datetime | None = None
    exit_price: Decimal | None = None
    exit_reason: str | None = None
    source_observation_hashes: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ShadowCycleCursor:
    """Immutable read view used only to request the next exact source interval."""

    plan: ShadowObservationPlan
    lifecycle: ShadowLifecycle


class ShadowObservationProgram(Protocol):
    @property
    def program_hash(self) -> str: ...

    @property
    def frozen_at(self) -> datetime: ...


class ShadowObservationPlan(Protocol):
    """Read-only observation identity; not a promotion-qualified Shadow plan."""

    @property
    def id(self) -> uuid.UUID: ...

    @property
    def program(self) -> ShadowObservationProgram: ...

    @property
    def cohort(self) -> ShadowCohort: ...

    @property
    def parameter_hash(self) -> str: ...

    @property
    def paper_plan(self) -> PaperTradePlan: ...


def apply_shadow_observation(
    *,
    plan: ShadowObservationPlan,
    lifecycle: ShadowLifecycle,
    observation: ShadowCycleObservation,
    holding_session: int,
    highest_complete_close: Decimal | None = None,
    highest_complete_close_at: datetime | None = None,
    event_snapshot_current: bool = False,
    mandatory_event_exit_due: bool = False,
    research_entry_plan: PaperTradePlan | None = None,
    complete_close_through_at: datetime | None = None,
    complete_close_expected_at: datetime | None = None,
) -> ShadowLifecycle:
    """Apply ordered facts, reusing the exact production entry eligibility machine.

    The two close-coverage times are recorded for trailing-dead-money-v2 plans
    only (W-04) and feed the production exit machine's freshness check.
    """
    if research_entry_plan is not None and (
        isinstance(plan, ShadowPlan)
        or research_entry_plan != replace(
            plan.paper_plan, pullback_low=plan.paper_plan.initial_stop
        )
    ):
        raise ValueError("Research override may change only the prefill cancellation floor.")
    if lifecycle.state in {
        ShadowPlanState.CANCELED,
        ShadowPlanState.CLOSED,
        ShadowPlanState.INCOMPLETE,
    }:
        return lifecycle
    if (
        observation.shadow_plan_id != plan.id
        or observation.program_hash != plan.program.program_hash
        or observation.cohort is not plan.cohort
        or observation.parameter_hash != plan.parameter_hash
        or observation.plan_decision_hash != plan.paper_plan.decision_hash
        or observation.received_at <= plan.program.frozen_at
    ):
        return _incomplete(lifecycle, observation, ("SHADOW_OBSERVATION_IDENTITY_MISMATCH",))
    if holding_session < 0:
        raise ValueError("Holding session cannot be negative.")
    continuity = _continuity_reasons(lifecycle, observation)
    if continuity:
        return _incomplete(lifecycle, observation, continuity)
    observation_hash = observation.observation_hash
    source_hashes = (*lifecycle.source_observation_hashes, observation_hash)
    health_reasons = _health_reasons(observation)
    if health_reasons:
        return _incomplete(lifecycle, observation, health_reasons)

    if lifecycle.state is ShadowPlanState.WAITING:
        execution = PaperExecution(
            setup_key=plan.paper_plan.setup_key,
            plan_decision_hash=plan.paper_plan.decision_hash,
            client_order_id=f"shadow-{plan.id.hex[:24]}",
            requested_quantity=plan.paper_plan.quantity,
            state=PaperExecutionState.PUBLISHED,
        )
        # This flag asks the production state machine what *would* happen.  The
        # result is never passed to request_submission or a broker adapter.
        counterfactual_gates = replace(
            observation.gates,
            provider_connectivity_enabled=True,
            paper_order_submission_enabled=True,
            live_execution_enabled=False,
        )
        review = check_plan_eligibility(
            plan=research_entry_plan or plan.paper_plan,
            execution=execution,
            gates=counterfactual_gates,
            approval=ExecutionApproval(status=ApprovalStatus.NOT_REQUIRED),
            observation=observation.activation,
            now=observation.evidence_cutoff_at,
        )
        if review.outcome is EligibilityOutcome.WAIT:
            return _advance_lifecycle(lifecycle, observation, source_hashes, reasons=review.reasons)
        if review.outcome is EligibilityOutcome.CANCEL_PERMANENTLY:
            return _advance_lifecycle(
                lifecycle,
                observation,
                source_hashes,
                state=ShadowPlanState.CANCELED,
                reasons=review.reasons,
            )
        if review.outcome is not EligibilityOutcome.ELIGIBLE:
            return _advance_lifecycle(
                lifecycle,
                observation,
                source_hashes,
                state=ShadowPlanState.INCOMPLETE,
                reasons=review.reasons,
            )
        return replace(
            lifecycle,
            state=ShadowPlanState.ENTRY_PENDING,
            entry_decided_at=observation.evidence_cutoff_at,
            last_sequence=observation.sequence,
            last_observation_hash=observation_hash,
            last_received_at=observation.received_at,
            last_evidence_cutoff_at=observation.evidence_cutoff_at,
            last_provider_trade_at=observation.activation.last_trade_at,
            source_observation_hashes=source_hashes,
            reason_codes=review.reasons,
        )
    if lifecycle.state is ShadowPlanState.ENTRY_PENDING:
        interval_reasons = _interval_reasons(lifecycle, observation)
        if interval_reasons:
            return _incomplete(lifecycle, observation, interval_reasons)
        if (
            lifecycle.entry_decided_at is None
            or observation.activation.quote_at <= lifecycle.entry_decided_at
            or observation.activation.quote_at > observation.evidence_cutoff_at
        ):
            return _incomplete(
                lifecycle,
                observation,
                ("SHADOW_POST_DECISION_QUOTE_NOT_PROVEN",),
            )
        if observation.activation.ask > plan.paper_plan.maximum_entry:
            return _advance_lifecycle(lifecycle, observation, source_hashes)
        # Mirror production's later poll, but never award a better synthetic
        # price than the frozen marketable-limit cap.
        entry = plan.paper_plan.maximum_entry
        risk = entry - plan.paper_plan.initial_stop
        if risk <= 0:
            return _incomplete(lifecycle, observation, ("SHADOW_ENTRY_RISK_INVALID",))
        return replace(
            lifecycle,
            state=ShadowPlanState.OPEN,
            # Eligibility above uses the latest quote, not the historical
            # interval minimum: never backdate this fill to a different quote.
            entry_at=observation.activation.quote_at,
            entry_price=entry,
            quantity=plan.paper_plan.quantity,
            remaining_quantity=plan.paper_plan.quantity,
            first_target=entry + Decimal("1.50") * risk,
            highest_complete_close=highest_complete_close,
            exit_state=new_paper_exit(plan.paper_plan),
            synthetic_position_quantity=plan.paper_plan.quantity,
            confirmed_stop=plan.paper_plan.initial_stop,
            last_sequence=observation.sequence,
            last_observation_hash=observation_hash,
            last_received_at=observation.received_at,
            last_evidence_cutoff_at=observation.evidence_cutoff_at,
            last_provider_trade_at=observation.activation.last_trade_at,
            source_observation_hashes=source_hashes,
            reason_codes=("SHADOW_POST_DECISION_LIMIT_FILL_PROVEN",),
        )
    return _apply_shadow_exit(
        plan=plan,
        lifecycle=lifecycle,
        observation=observation,
        holding_session=holding_session,
        highest_complete_close=highest_complete_close,
        highest_complete_close_at=highest_complete_close_at,
        event_snapshot_current=event_snapshot_current,
        mandatory_event_exit_due=mandatory_event_exit_due,
        source_hashes=source_hashes,
        complete_close_through_at=complete_close_through_at,
        complete_close_expected_at=complete_close_expected_at,
    )


def _continuity_reasons(
    lifecycle: ShadowLifecycle, observation: ShadowCycleObservation
) -> tuple[str, ...]:
    reasons: list[str] = []
    if observation.sequence != lifecycle.last_sequence + 1:
        reasons.append("SHADOW_OBSERVATION_SEQUENCE_GAP")
    if observation.previous_observation_hash != lifecycle.last_observation_hash:
        reasons.append("SHADOW_OBSERVATION_CHAIN_MISMATCH")
    if (
        lifecycle.last_received_at is not None
        and observation.received_at <= lifecycle.last_received_at
    ):
        reasons.append("SHADOW_OBSERVATION_TIME_NOT_STRICTLY_ORDERED")
    if lifecycle.last_evidence_cutoff_at is not None:
        if observation.evidence_cutoff_at <= lifecycle.last_evidence_cutoff_at:
            reasons.append("SHADOW_EVIDENCE_CUTOFF_NOT_STRICTLY_ORDERED")
        elif (
            lifecycle.last_evidence_cutoff_at.date() == observation.market_session
            and observation.evidence_cutoff_at - lifecycle.last_evidence_cutoff_at
            > MAX_OBSERVATION_GAP
            and not observation.interval_complete
        ):
            reasons.append("SHADOW_EVIDENCE_CUTOFF_GAP")
    return tuple(reasons)


def _interval_reasons(
    lifecycle: ShadowLifecycle, observation: ShadowCycleObservation
) -> tuple[str, ...]:
    if (
        not observation.interval_complete
        or observation.interval_started_at is None
        or observation.interval_ended_at is None
        or observation.interval_low_trade is None
        or observation.interval_min_ask is None
        or observation.interval_min_ask_at is None
        or observation.interval_evidence_hash is None
        or lifecycle.last_provider_trade_at is None
    ):
        return ("SHADOW_INTERVAL_EXECUTION_EVIDENCE_INCOMPLETE",)
    expected_start = (
        lifecycle.last_evidence_cutoff_at
        if lifecycle.last_evidence_cutoff_at is not None
        and lifecycle.last_evidence_cutoff_at.date() == observation.market_session
        else observation.regular_window_started_at
    )
    if (
        observation.interval_started_at != expected_start
        or observation.interval_ended_at != observation.evidence_cutoff_at
    ):
        return ("SHADOW_INTERVAL_EXECUTION_COVERAGE_GAP",)
    return ()


def _advance_lifecycle(
    lifecycle: ShadowLifecycle,
    observation: ShadowCycleObservation,
    source_hashes: tuple[str, ...],
    *,
    state: ShadowPlanState | None = None,
    reasons: tuple[str, ...] = (),
) -> ShadowLifecycle:
    return replace(
        lifecycle,
        state=lifecycle.state if state is None else state,
        last_sequence=observation.sequence,
        last_observation_hash=observation.observation_hash,
        last_received_at=observation.received_at,
        last_evidence_cutoff_at=observation.evidence_cutoff_at,
        last_provider_trade_at=observation.activation.last_trade_at,
        source_observation_hashes=source_hashes,
        reason_codes=reasons,
    )


def _health_reasons(observation: ShadowCycleObservation) -> tuple[str, ...]:
    reasons: list[str] = []
    if not observation.worker_healthy:
        reasons.append("SHADOW_WORKER_UNHEALTHY")
    if not observation.broker_healthy:
        reasons.append("SHADOW_BROKER_UNHEALTHY")
    if not observation.reconciliation_healthy:
        reasons.append("SHADOW_RECONCILIATION_UNHEALTHY")
    return tuple(reasons)


def _incomplete(
    lifecycle: ShadowLifecycle,
    observation: ShadowCycleObservation,
    reasons: tuple[str, ...],
) -> ShadowLifecycle:
    return replace(
        lifecycle,
        state=ShadowPlanState.INCOMPLETE,
        last_sequence=observation.sequence,
        last_observation_hash=observation.observation_hash,
        last_received_at=observation.received_at,
        last_evidence_cutoff_at=observation.evidence_cutoff_at,
        last_provider_trade_at=observation.activation.last_trade_at,
        source_observation_hashes=(
            *lifecycle.source_observation_hashes,
            observation.observation_hash,
        ),
        reason_codes=tuple(sorted(set(reasons))),
    )


def _apply_shadow_exit(
    plan: ShadowObservationPlan,
    lifecycle: ShadowLifecycle,
    observation: ShadowCycleObservation,
    holding_session: int,
    highest_complete_close: Decimal | None,
    highest_complete_close_at: datetime | None,
    event_snapshot_current: bool,
    mandatory_event_exit_due: bool,
    source_hashes: tuple[str, ...],
    complete_close_through_at: datetime | None = None,
    complete_close_expected_at: datetime | None = None,
) -> ShadowLifecycle:
    assert lifecycle.entry_price is not None
    assert lifecycle.entry_at is not None
    interval_reasons = _interval_reasons(lifecycle, observation)
    if interval_reasons:
        return _incomplete(lifecycle, observation, interval_reasons)
    if observation.interval_market_coverage not in {
        "CONSOLIDATED",
        "CONSOLIDATED_MINUTE",
    }:
        return _incomplete(
            lifecycle,
            observation,
            ("SHADOW_PROTECTIVE_INTERVAL_NOT_CONSOLIDATED",),
        )
    assert observation.interval_low_trade is not None
    exit_state = lifecycle.exit_state or new_paper_exit(plan.paper_plan)
    position = lifecycle.synthetic_position_quantity
    stop = lifecycle.confirmed_stop or plan.paper_plan.initial_stop
    realized_pnl = lifecycle.realized_pnl
    pending = lifecycle.pending_exit_command
    first_reduction_filled = exit_state.first_reduction_filled_quantity
    first_reduction_client: str | None = None
    first_reduction_terminal = False
    runner_client: str | None = None
    full_exit_client: str | None = None
    full_exit_terminal = False
    protective_triggered = lifecycle.protective_exit_pending
    # Any synthetic sell is filled at the worst observed trade in the complete
    # interval. This is deliberately conservative and cannot hide an intracycle
    # resident-stop breach followed by a rebound.
    current_price = observation.interval_low_trade
    risk_notional = Decimal(lifecycle.quantity) * (
        lifecycle.entry_price - plan.paper_plan.initial_stop
    )
    unrealized_pnl = Decimal(position) * (current_price - lifecycle.entry_price)
    drawdown_r = max(Decimal("0"), -(realized_pnl + unrealized_pnl) / risk_notional)
    maximum_drawdown_r = max(lifecycle.maximum_drawdown_r, drawdown_r)

    interval_stop_crossed = observation.interval_low_trade <= stop
    if lifecycle.protective_exit_pending or interval_stop_crossed:
        protective_triggered = True
        realized_pnl += Decimal(position) * (current_price - lifecycle.entry_price)
        position = 0
    elif pending is not None:
        if pending.kind is PaperExitCommandKind.FIRST_REDUCTION:
            first_reduction_filled = pending.quantity
            first_reduction_client = pending.command_id
            first_reduction_terminal = True
            position -= pending.quantity
            realized_pnl += Decimal(pending.quantity) * (current_price - lifecycle.entry_price)
        elif pending.kind is PaperExitCommandKind.RAISE_RUNNER_STOP:
            runner_client = pending.command_id
            if pending.stop_price is None:
                return replace(lifecycle, state=ShadowPlanState.INCOMPLETE)
            stop = pending.stop_price
        elif pending.kind in {
            PaperExitCommandKind.EMERGENCY_EXIT,
            PaperExitCommandKind.EVENT_EXIT,
            PaperExitCommandKind.TIME_EXIT,
        }:
            full_exit_client = pending.command_id
            full_exit_terminal = True
            realized_pnl += Decimal(position) * (current_price - lifecycle.entry_price)
            position = 0
        else:
            return replace(
                lifecycle,
                state=ShadowPlanState.INCOMPLETE,
                reason_codes=("SHADOW_UNSUPPORTED_EXIT_COMMAND",),
            )
    fill = EntryFillFact(
        fill_id=f"shadow-entry:{plan.id}",
        quantity=lifecycle.quantity,
        price=lifecycle.entry_price,
        filled_at=lifecycle.entry_at,
    )
    highest = highest_complete_close or lifecycle.highest_complete_close or current_price
    exit_observation = ExitObservation(
        setup_key=plan.paper_plan.setup_key,
        plan_decision_hash=plan.paper_plan.decision_hash,
        symbol=plan.paper_plan.symbol,
        observed_at=observation.evidence_cutoff_at,
        # The broker fields below are the deterministic synthetic ledger at the
        # evidence cutoff, never a claim about a real broker account snapshot.
        broker_observed_at=observation.evidence_cutoff_at,
        broker_snapshot_complete=True,
        event_snapshot_current=event_snapshot_current,
        market_snapshot_current=True,
        regular_session_open=True,
        entry_client_order_id=exit_state.entry_client_order_id,
        entry_intent_status=EntryIntentStatus.FILLED,
        entry_fills=(fill,),
        broker_position_quantity=position,
        broker_available_long_quantity=0 if position else 0,
        aggregate_open_sell_quantity=position,
        confirmed_protective_quantity=position,
        confirmed_stop=stop if position else None,
        protective_triggered_or_filled=protective_triggered,
        emergency_exit_required=False,
        mandatory_event_exit_due=mandatory_event_exit_due,
        holding_day=max(1, holding_session),
        last_trade=current_price,
        last_trade_at=observation.activation.last_trade_at,
        highest_complete_close=highest,
        highest_complete_close_at=highest_complete_close_at,
        completed_closes=observation.completed_closes,
        completed_closes_at=observation.completed_closes_at,
        # Only v2 plans record a coverage pair (W-04); legacy plans keep theirs.
        completed_closes_expected_at=(
            complete_close_expected_at
            if complete_close_expected_at is not None
            else observation.completed_closes_expected_at
        ),
        complete_close_through_at=complete_close_through_at,
        session_close_at=observation.regular_window_ended_at,
        first_reduction_filled_quantity=first_reduction_filled,
        first_reduction_client_order_id=first_reduction_client,
        first_reduction_order_terminal=first_reduction_terminal,
        runner_stop_client_order_id=runner_client,
        runner_stop_order_terminal=False,
        full_exit_client_order_id=full_exit_client,
        full_exit_order_terminal=full_exit_terminal,
    )
    transition = apply_exit_observation(exit_state, plan.paper_plan, exit_observation)
    if transition.exit.phase is PaperExitPhase.QUARANTINED:
        return replace(
            lifecycle,
            state=ShadowPlanState.INCOMPLETE,
            exit_state=transition.exit,
            last_sequence=observation.sequence,
            last_observation_hash=observation.observation_hash,
            last_received_at=observation.received_at,
            last_provider_trade_at=observation.activation.last_trade_at,
            source_observation_hashes=source_hashes,
            reason_codes=transition.discrepancy_codes,
        )
    next_command = transition.commands[0] if transition.commands else None
    if len(transition.commands) > 1:
        return replace(
            lifecycle,
            state=ShadowPlanState.INCOMPLETE,
            reason_codes=("SHADOW_EXIT_COMMAND_AMBIGUOUS",),
        )
    if transition.exit.phase is PaperExitPhase.CLOSED:
        initial_risk_notional = Decimal(lifecycle.quantity) * (
            lifecycle.entry_price - plan.paper_plan.initial_stop
        )
        entry_notional = Decimal(lifecycle.quantity) * lifecycle.entry_price
        realized_r = realized_pnl / initial_risk_notional
        gross_return = realized_pnl / entry_notional
        reason = (
            "PROTECTIVE_STOP"
            if protective_triggered
            else (pending.kind.value if pending is not None else "PRODUCTION_EXIT_CLOSED")
        )
        return replace(
            lifecycle,
            state=ShadowPlanState.CLOSED,
            exit_state=transition.exit,
            synthetic_position_quantity=0,
            remaining_quantity=0,
            pending_exit_command=None,
            protective_exit_pending=False,
            realized_pnl=realized_pnl,
            maximum_drawdown_r=maximum_drawdown_r,
            realized_r=realized_r,
            gross_return=gross_return,
            exit_at=observation.evidence_cutoff_at,
            exit_price=current_price,
            exit_reason=reason,
            last_sequence=observation.sequence,
            last_observation_hash=observation.observation_hash,
            last_received_at=observation.received_at,
            last_evidence_cutoff_at=observation.evidence_cutoff_at,
            last_provider_trade_at=observation.activation.last_trade_at,
            source_observation_hashes=source_hashes,
            reason_codes=(),
        )
    shadow_state = (
        ShadowPlanState.REDUCED
        if transition.exit.first_reduction_filled_quantity > 0
        else ShadowPlanState.OPEN
    )
    return replace(
        lifecycle,
        state=shadow_state,
        exit_state=transition.exit,
        synthetic_position_quantity=position,
        remaining_quantity=position,
        confirmed_stop=stop,
        pending_exit_command=next_command,
        protective_exit_pending=protective_triggered,
        realized_pnl=realized_pnl,
        maximum_drawdown_r=maximum_drawdown_r,
        highest_complete_close=highest,
        last_sequence=observation.sequence,
        last_observation_hash=observation.observation_hash,
        last_received_at=observation.received_at,
        last_evidence_cutoff_at=observation.evidence_cutoff_at,
        last_provider_trade_at=observation.activation.last_trade_at,
        source_observation_hashes=source_hashes,
        reason_codes=tuple(command.kind.value for command in transition.commands),
    )


@dataclass(frozen=True, slots=True)
class ShadowOutcome:
    plan_id: uuid.UUID
    program_id: uuid.UUID
    program_hash: str
    cohort: ShadowCohort
    parameter_hash: str
    plan_decision_hash: str
    entry_at: datetime
    exit_at: datetime
    exit_session: date
    realized_r: Decimal
    gross_return: Decimal
    maximum_drawdown_r: Decimal
    source_observation_hashes: tuple[str, ...]
    complete: bool = True

    def __post_init__(self) -> None:
        if (
            self.plan_id.int == 0
            or self.program_id.int == 0
            or _aware(self.entry_at, "entry_at") >= _aware(self.exit_at, "exit_at")
            or not self.realized_r.is_finite()
            or not self.gross_return.is_finite()
            or not self.maximum_drawdown_r.is_finite()
            or self.maximum_drawdown_r < 0
            or not self.source_observation_hashes
        ):
            raise ValueError("Shadow outcome is malformed.")
        for value, name in (
            (self.program_hash, "program_hash"),
            (self.parameter_hash, "parameter_hash"),
            (self.plan_decision_hash, "plan_decision_hash"),
        ):
            _digest(value, name)
        for value in self.source_observation_hashes:
            _digest(value, "source_observation_hash")

    @property
    def outcome_hash(self) -> str:
        return _hash(asdict(self))


@dataclass(frozen=True, slots=True)
class ShadowValuationRequest:
    """One missing historical price, independent of execution observations."""

    program_id: uuid.UUID
    instrument_id: uuid.UUID
    symbol: str
    point_at: datetime

    def __post_init__(self) -> None:
        _aware(self.point_at, "valuation point_at")
        if (
            self.program_id.int == 0
            or self.instrument_id.int == 0
            or not self.symbol
            or len(self.symbol) > 16
            or self.symbol != self.symbol.strip().upper()
        ):
            raise ValueError("Shadow valuation request identity is invalid.")


@dataclass(frozen=True, slots=True)
class ShadowValuationMark:
    program_id: uuid.UUID
    instrument_id: uuid.UUID
    symbol: str
    point_at: datetime
    price: Decimal
    trade_at: datetime
    requested_start: datetime
    requested_end: datetime
    provider: str
    feed: str
    page_hashes: tuple[str, ...]
    source_hash: str
    queried_at: datetime

    def __post_init__(self) -> None:
        ShadowValuationRequest(self.program_id, self.instrument_id, self.symbol, self.point_at)
        for key in ("trade_at", "requested_start", "requested_end", "queried_at"):
            _aware(getattr(self, key), f"valuation {key}")
        _digest(self.source_hash, "valuation source_hash")
        for page_hash in self.page_hashes:
            _digest(page_hash, "valuation page_hash")
        if (
            not self.price.is_finite()
            or self.price <= 0
            or self.requested_start != self.point_at - timedelta(seconds=60)
            or self.requested_end != self.point_at
            or not self.requested_start <= self.trade_at <= self.point_at <= self.queried_at
            or self.provider != "ALPACA_MARKET_DATA"
            or self.feed not in {"iex", "sip"}
            or not 0 < len(self.page_hashes) <= 64
        ):
            raise ValueError("Shadow historical valuation evidence is invalid.")

    @property
    def mark_hash(self) -> str:
        return _hash(asdict(self))


@dataclass(frozen=True, slots=True)
class ShadowEquityPoint:
    observed_at: datetime
    equity: Decimal
    source_hash: str

    def __post_init__(self) -> None:
        _aware(self.observed_at, "equity point observed_at")
        _digest(self.source_hash, "equity point source_hash")
        if not self.equity.is_finite() or self.equity <= 0:
            raise ValueError("Shadow cohort equity must be finite and positive.")


@dataclass(frozen=True, slots=True)
class ShadowPromotionContext:
    holdout_sessions: int
    expected_base_plan_ids: tuple[uuid.UUID, ...]
    expected_challenger_plan_ids: tuple[uuid.UUID, ...]
    expected_outcome_plan_ids: tuple[uuid.UUID, ...]
    terminal_plan_ids: tuple[uuid.UUID, ...]
    incomplete_plan_ids: tuple[uuid.UUID, ...]
    complete_session_dates: tuple[date, ...]
    expected_session_dates: tuple[date, ...]
    universe_release_hashes: tuple[str, ...]
    market_calendar_hash: str
    planning_policy_hash: str
    risk_envelope_hash: str
    current_risk_envelope_hash: str
    checkpoint_status: str
    checkpoint_observed_at: datetime
    real_paper_open_positions: int
    real_paper_nonterminal_entries: int
    circuit_breaker_open: bool
    base_equity_curve: tuple[ShadowEquityPoint, ...]
    challenger_equity_curve: tuple[ShadowEquityPoint, ...]
    concurrency_ambiguous: bool = False
    # Buy-and-hold return of the core ETF (QQQ) from the program freeze to the
    # evidence cutoff, from stored complete closes; None keeps the verdict
    # INCOMPLETE (the standing challenger cannot be scored).
    core_only_return: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ShadowPromotionAssessment:
    status: str
    reason_codes: tuple[str, ...]
    promotable: bool
    complete: bool
    evidence_cutoff: datetime
    evidence_hash: str
    metrics: Mapping[str, object]
    paper_authority: bool = False
    live_authority: bool = False


def assess_shadow_promotion(
    *,
    program: FrozenShadowProgram,
    outcomes: Sequence[ShadowOutcome],
    context: ShadowPromotionContext,
    now: datetime,
) -> ShadowPromotionAssessment:
    """Gate Paper promotion on complete, future, paired Shadow evidence only.

    Legacy (prospective-shadow-v1) programs only. A generation program is
    judged once, at its terminal read, under paper-auto-promotion-v3.
    """
    if program.is_generation:
        raise ValueError("Generation programs are assessed only at their terminal read.")
    window = program.planning_window_sessions
    current = _aware(now, "now")
    checkpoint_at = _aware(context.checkpoint_observed_at, "checkpoint_observed_at")
    source_hashes = tuple(sorted(outcome.outcome_hash for outcome in outcomes))
    base = _cohort_metrics(
        outcomes,
        ShadowCohort.BASE,
        equity_curve=context.base_equity_curve,
    )
    challenger = _cohort_metrics(
        outcomes,
        ShadowCohort.CHALLENGER,
        equity_curve=context.challenger_equity_curve,
    )
    metrics: dict[str, object] = {
        "schema_version": SHADOW_SCHEMA_VERSION,
        "evaluator_version": SHADOW_EVALUATOR_VERSION,
        "program_hash": program.program_hash,
        "holdout_started_on": program.holdout_started_on.isoformat(),
        "holdout_sessions": context.holdout_sessions,
        "expected_base_plan_ids": sorted(str(value) for value in context.expected_base_plan_ids),
        "expected_challenger_plan_ids": sorted(
            str(value) for value in context.expected_challenger_plan_ids
        ),
        "expected_outcome_plan_ids": sorted(
            str(value) for value in context.expected_outcome_plan_ids
        ),
        "terminal_plan_ids": sorted(str(value) for value in context.terminal_plan_ids),
        "incomplete_plan_ids": sorted(str(value) for value in context.incomplete_plan_ids),
        "complete_session_dates": sorted(
            value.isoformat() for value in context.complete_session_dates
        ),
        "expected_session_dates": sorted(
            value.isoformat() for value in context.expected_session_dates
        ),
        "universe_release_hashes": sorted(context.universe_release_hashes),
        "market_calendar_hash": context.market_calendar_hash,
        "planning_policy_hash": context.planning_policy_hash,
        "base": base,
        "challenger": challenger,
        "risk_envelope_hash": context.risk_envelope_hash,
        "current_risk_envelope_hash": context.current_risk_envelope_hash,
        "source_outcome_hashes": list(source_hashes),
        "historical_evidence_role": "NOMINATION_ONLY_NON_PROMOTABLE",
        "autopilot_policy_version": AUTOPILOT_POLICY_VERSION,
        "core_only": {
            "symbol": CORE_SYMBOL,
            "return": (
                None if context.core_only_return is None else str(context.core_only_return)
            ),
        },
        "paper_authority": False,
        "live_authority": False,
    }
    incomplete: list[str] = []
    rejected: list[str] = []
    promotion_blocked: list[str] = []
    session_window_complete = bool(
        context.holdout_sessions == window
        and tuple(sorted(context.complete_session_dates))
        == tuple(sorted(context.expected_session_dates))
        and len(set(context.expected_session_dates)) == window
    )
    if not _paired_equity_curves_complete(program, context, evidence_cutoff=current):
        incomplete.append("SHADOW_PORTFOLIO_EQUITY_CURVE_INCOMPLETE")
    if context.holdout_sessions != window:
        incomplete.append("SHADOW_HOLDOUT_SESSIONS_INSUFFICIENT")
    expected_base = set(context.expected_base_plan_ids)
    expected_challenger = set(context.expected_challenger_plan_ids)
    expected = expected_base | expected_challenger
    outcome_plan_ids = {outcome.plan_id for outcome in outcomes}
    if (
        len(expected)
        != len(context.expected_base_plan_ids) + len(context.expected_challenger_plan_ids)
        or set(context.terminal_plan_ids) != expected
        or bool(context.incomplete_plan_ids)
        or not set(context.expected_outcome_plan_ids).issubset(expected)
        or outcome_plan_ids != set(context.expected_outcome_plan_ids)
        or len(outcome_plan_ids) != len(outcomes)
    ):
        incomplete.append("SHADOW_PLAN_COVERAGE_INCOMPLETE")
    if (
        tuple(sorted(context.complete_session_dates))
        != tuple(sorted(context.expected_session_dates))
        or len(set(context.expected_session_dates)) != context.holdout_sessions
    ):
        incomplete.append("SHADOW_SESSION_COVERAGE_INCOMPLETE")
    for digest in (
        *context.universe_release_hashes,
        context.market_calendar_hash,
        context.planning_policy_hash,
    ):
        try:
            _digest(digest, "prospective source hash")
        except ValueError:
            incomplete.append("SHADOW_SOURCE_IDENTITY_INVALID")
            break
    if (
        context.market_calendar_hash != program.market_calendar_hash
        or context.planning_policy_hash != program.planning_policy_hash
        or not context.universe_release_hashes
    ):
        incomplete.append("SHADOW_FROZEN_SOURCE_IDENTITY_MISMATCH")
    if any(
        outcome.program_id != program.id
        or outcome.program_hash != program.program_hash
        or (
            outcome.cohort is ShadowCohort.BASE
            and outcome.parameter_hash != program.base_parameter_hash
        )
        or (
            outcome.cohort is ShadowCohort.CHALLENGER
            and outcome.parameter_hash != program.challenger_parameter_hash
        )
        or outcome.entry_at <= program.frozen_at
        or outcome.exit_at <= outcome.entry_at
        for outcome in outcomes
    ):
        incomplete.append("SHADOW_OUTCOME_IDENTITY_MISMATCH")
    if context.concurrency_ambiguous:
        incomplete.append("SHADOW_CONCURRENCY_AMBIGUOUS")
    if len(source_hashes) != len(set(source_hashes)):
        incomplete.append("SHADOW_OUTCOME_HASH_DUPLICATE")
    challenger_trades = _integer_metric(challenger, "trades")
    challenger_exit_sessions = _integer_metric(challenger, "exit_sessions")
    if challenger_trades < MINIMUM_CHALLENGER_TRADES:
        (rejected if session_window_complete else incomplete).append(
            "SHADOW_CHALLENGER_TRADES_INSUFFICIENT"
        )
    if challenger_exit_sessions < MINIMUM_CHALLENGER_EXIT_SESSIONS:
        (rejected if session_window_complete else incomplete).append(
            "SHADOW_CHALLENGER_EXIT_SESSIONS_INSUFFICIENT"
        )
    if context.risk_envelope_hash != program.risk_envelope_hash:
        incomplete.append("SHADOW_FROZEN_RISK_ENVELOPE_MISMATCH")
    if context.current_risk_envelope_hash != program.risk_envelope_hash:
        promotion_blocked.append("SHADOW_CURRENT_RISK_ENVELOPE_CHANGED")
    if (
        context.checkpoint_status != "CLEAR"
        or checkpoint_at > current
        or current - checkpoint_at > MAX_CHECKPOINT_AGE
    ):
        promotion_blocked.append("SHADOW_PROMOTION_REQUIRES_FRESH_CLEAR_CHECKPOINT")
    if context.real_paper_open_positions != 0:
        promotion_blocked.append("SHADOW_PROMOTION_REQUIRES_ZERO_REAL_PAPER_POSITIONS")
    if context.real_paper_nonterminal_entries != 0:
        promotion_blocked.append("SHADOW_PROMOTION_REQUIRES_ZERO_REAL_PAPER_ENTRIES")
    if context.circuit_breaker_open:
        promotion_blocked.append("SHADOW_PROMOTION_BLOCKED_BY_CIRCUIT_BREAKER")

    # Paper autopilot envelope v2 (docs/19 section 6): >= 250 trades (above),
    # average R >= +0.15 and >= Base + 0.10 over the same window, profit factor
    # >= 1.0, drawdown not worse by > 2pp, and not below holding the core ETF.
    envelope = shadow_rejection_reasons(
        ShadowComparison(
            challenger_trades=challenger_trades,
            challenger_average_r=_optional_decimal(challenger["average_r"]),
            base_average_r=_optional_decimal(base["average_r"]),
            challenger_drawdown=Decimal(str(challenger["portfolio_drawdown_fraction"])),
            base_drawdown=Decimal(str(base["portfolio_drawdown_fraction"])),
            challenger_profit_factor=_optional_decimal(challenger["profit_factor"]),
            challenger_profit_factor_unbounded=bool(challenger["profit_factor_unbounded"]),
            challenger_return=_optional_decimal(challenger["portfolio_return"]),
            core_only_return=context.core_only_return,
        )
    )
    for reason in envelope:
        if reason == "SHADOW_CHALLENGER_TRADES_INSUFFICIENT":
            continue  # Classified above (incomplete until the window completes).
        if reason in {
            "SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE",
            "SHADOW_CHALLENGER_PROFIT_FACTOR_UNAVAILABLE",
        }:
            (rejected if session_window_complete else incomplete).append(reason)
        elif reason == "SHADOW_CHALLENGER_CORE_ONLY_BENCHMARK_UNAVAILABLE":
            # Missing core closes can delay a passing Challenger (never a
            # pass), but must not keep a rejected generation active.
            promotion_blocked.append(reason)
        else:
            rejected.append(reason)

    if incomplete:
        status = "INCOMPLETE"
        reasons = tuple(sorted(set(incomplete)))
    elif rejected:
        status = "REJECTED"
        reasons = tuple(sorted(set(rejected)))
    elif promotion_blocked:
        # Switching safety can delay a passing Challenger, but must not keep a
        # fully observed, rejected generation active indefinitely.
        status = "INCOMPLETE"
        reasons = tuple(sorted(set(promotion_blocked)))
    else:
        status = "QUALIFIED"
        reasons = ()
    safety_context = {
        "checkpoint_status": context.checkpoint_status,
        "checkpoint_observed_at": checkpoint_at,
        "real_paper_open_positions": context.real_paper_open_positions,
        "real_paper_nonterminal_entries": context.real_paper_nonterminal_entries,
        "circuit_breaker_open": context.circuit_breaker_open,
        "concurrency_ambiguous": context.concurrency_ambiguous,
        "evaluated_at": current,
    }
    metrics["safety_context"] = safety_context
    verdict_input = {
        "evidence": metrics,
        "safety_context": safety_context,
        "status": status,
        "reason_codes": reasons,
        "promotable": status == "QUALIFIED",
    }
    return ShadowPromotionAssessment(
        status=status,
        reason_codes=reasons,
        promotable=status == "QUALIFIED",
        complete=status != "INCOMPLETE",
        evidence_cutoff=current,
        evidence_hash=_hash(verdict_input),
        metrics=metrics,
    )


def _cohort_metrics(
    outcomes: Sequence[ShadowOutcome],
    cohort: ShadowCohort,
    *,
    equity_curve: tuple[ShadowEquityPoint, ...],
) -> dict[str, object]:
    selected = tuple(
        sorted(
            (outcome for outcome in outcomes if outcome.cohort is cohort),
            key=lambda outcome: (outcome.exit_at, str(outcome.plan_id)),
        )
    )
    values = tuple(outcome.realized_r for outcome in selected)
    wins = sum((value for value in values if value > 0), Decimal("0"))
    losses = -sum((value for value in values if value < 0), Decimal("0"))
    average = None if not values else sum(values, Decimal("0")) / Decimal(len(values))
    profit_factor = wins / losses if losses > 0 else None
    maximum_trade_drawdown = max(
        (outcome.maximum_drawdown_r for outcome in selected), default=Decimal("0")
    )
    risk_unit = RESEARCH_STARTING_CAPITAL * Decimal(
        str(PRODUCTION_RISK_ENVELOPE["per_trade_risk_fraction"])
    )
    portfolio_drawdown = shadow_portfolio_drawdown_r(equity_curve, risk_unit=risk_unit)
    drawdown_fraction = (
        maximum_drawdown_fraction(point.equity for point in equity_curve)
        if equity_curve else Decimal("0")
    )
    portfolio_return = (
        None
        if len(equity_curve) < 2
        else (equity_curve[-1].equity - equity_curve[0].equity) / equity_curve[0].equity
    )
    return {
        "trades": len(values),
        "exit_sessions": len({outcome.exit_session for outcome in selected}),
        "average_r": None if average is None else str(average),
        "profit_factor": None if profit_factor is None else str(profit_factor),
        "profit_factor_unbounded": bool(wins > 0 and losses == 0),
        "maximum_trade_drawdown_r": str(maximum_trade_drawdown),
        "portfolio_drawdown_r": str(portfolio_drawdown),
        "portfolio_drawdown_fraction": str(drawdown_fraction),
        "portfolio_return": None if portfolio_return is None else str(portfolio_return),
        "portfolio_risk_unit": str(risk_unit),
        "equity_curve_hash": _hash(tuple(asdict(point) for point in equity_curve)),
        "equity_curve_source_hashes": [point.source_hash for point in equity_curve],
    }


def _paired_equity_curves_complete(
    program: FrozenShadowProgram,
    context: ShadowPromotionContext,
    *,
    evidence_cutoff: datetime,
) -> bool:
    base = context.base_equity_curve
    challenger = context.challenger_equity_curve
    if len(base) < 2 or len(challenger) < 2 or len(base) != len(challenger):
        return False
    base_times = tuple(point.observed_at for point in base)
    challenger_times = tuple(point.observed_at for point in challenger)
    if base_times != challenger_times or len(set(base_times)) != len(base_times):
        return False
    if tuple(sorted(base_times)) != base_times:
        return False
    return bool(
        base_times[0] == program.frozen_at
        and base_times[-1] == evidence_cutoff
        and base[0].equity == program.initial_equity
        and challenger[0].equity == program.initial_equity
    )


def shadow_portfolio_drawdown_r(
    curve: tuple[ShadowEquityPoint, ...], *, risk_unit: Decimal
) -> Decimal:
    """Return synchronized portfolio peak-to-trough drawdown in frozen risk units."""
    if not curve or risk_unit <= 0:
        return Decimal("0")
    peak = curve[0].equity
    maximum = Decimal("0")
    for point in curve:
        peak = max(peak, point.equity)
        maximum = max(maximum, (peak - point.equity) / risk_unit)
    return maximum


def _optional_decimal(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _integer_metric(metrics: Mapping[str, object], key: str) -> int:
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Shadow {key} metric is invalid.")
    return value


def shadow_program_id(*, hypothesis_id: uuid.UUID, source_trial_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(SHADOW_NAMESPACE, f"program:{hypothesis_id}:{source_trial_id}")


def generation_program_id(*, generation_id: uuid.UUID, cohort_label: str) -> uuid.UUID:
    if cohort_label not in GENERATION_COHORT_LABELS:
        raise ValueError("Shadow generation cohort label is invalid.")
    return uuid.uuid5(SHADOW_NAMESPACE, f"generation-program:{generation_id}:{cohort_label}")


def shadow_program_identity(program: FrozenShadowProgram) -> uuid.UUID:
    """The deterministic ID a program must carry for its lifecycle version."""
    if program.is_generation:
        assert program.generation_id is not None and program.cohort_label is not None
        return generation_program_id(
            generation_id=program.generation_id, cohort_label=program.cohort_label
        )
    assert program.hypothesis_id is not None and program.source_trial_id is not None
    return shadow_program_id(
        hypothesis_id=program.hypothesis_id, source_trial_id=program.source_trial_id
    )


def shadow_plan_id(*, program_id: uuid.UUID, cohort: ShadowCohort, decision_hash: str) -> uuid.UUID:
    _digest(decision_hash, "decision_hash")
    return uuid.uuid5(SHADOW_NAMESPACE, f"plan:{program_id}:{cohort.value}:{decision_hash}")


def shadow_evaluation_id(
    *,
    program_id: uuid.UUID,
    cohort: ShadowCohort,
    instrument_id: uuid.UUID,
    signal_session: date,
) -> uuid.UUID:
    return uuid.uuid5(
        SHADOW_NAMESPACE,
        f"evaluation:{program_id}:{cohort.value}:{instrument_id}:{signal_session.isoformat()}",
    )


def shadow_planning_run_id(
    *, program_id: uuid.UUID, cohort: ShadowCohort, signal_session: date
) -> uuid.UUID:
    return uuid.uuid5(
        SHADOW_NAMESPACE,
        f"planning-run:{program_id}:{cohort.value}:{signal_session.isoformat()}",
    )


def shadow_promotion_link_hash(
    *,
    program: FrozenShadowProgram,
    assessment_id: uuid.UUID,
    assessment_evidence_hash: str,
    activation_event_id: uuid.UUID,
    activated_strategy_version_id: uuid.UUID,
) -> str:
    _digest(assessment_evidence_hash, "assessment_evidence_hash")
    return _hash(
        {
            "schema_version": SHADOW_SCHEMA_VERSION,
            "program_id": str(program.id),
            "program_hash": program.program_hash,
            "assessment_id": str(assessment_id),
            "assessment_evidence_hash": assessment_evidence_hash,
            "activation_event_id": str(activation_event_id),
            "activated_strategy_version_id": str(activated_strategy_version_id),
            "paper_authority": True,
            "live_authority": False,
        }
    )


def assessment_json(assessment: ShadowPromotionAssessment) -> dict[str, Any]:
    return {
        "status": assessment.status,
        "reason_codes": list(assessment.reason_codes),
        "promotable": assessment.promotable,
        "complete": assessment.complete,
        "evidence_cutoff": assessment.evidence_cutoff.isoformat(),
        "evidence_hash": assessment.evidence_hash,
        "metrics": dict(assessment.metrics),
        "paper_authority": False,
        "live_authority": False,
    }
