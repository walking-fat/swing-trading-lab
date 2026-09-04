"""Concrete, fail-closed adapters for the Paper worker supervisor.

These adapters bind the worker's narrow protocols to durable PostgreSQL records,
provider reads, and the read-only Paper bootstrap workflow. Construction remains
strictly gated by the explicit Paper safety settings.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers import (
    AlpacaPaperAccount,
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPaperPosition,
    PaperOrderSemanticIdentity,
)
from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.execution import (
    CommandKind,
    EligibilityOutcome,
    ExecutionApproval,
    PaperExecution,
    PaperExecutionGates,
    check_plan_eligibility,
    new_paper_execution,
)
from swing_trading_assistant.ingestion import (
    BarIngestionError,
    normalize_market_calendar,
)
from swing_trading_assistant.paper_exit_observation import (
    PaperExitSlowFactsCache,
    PostgresPaperExitObservationSource,
)
from swing_trading_assistant.persistence import (
    BrokerCheckpointResult,
    ClaimedEntryIntent,
    KnownOpenOrders,
    KnownTerminalRecentOrders,
    PendingEntryPlan,
    PortfolioCommitment,
    PositionLine,
    PostgresPaperExecutionJournal,
    PostgresPaperExecutionRepository,
    PostgresPaperExitJournal,
    PreEntryBrokerCheckpointDraft,
    RecoverablePaperExit,
    RecoverablePaperWork,
)
from swing_trading_assistant.persistence.paper_execution import (
    canonical_hash,
    validate_circuit_transition,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    CORRELATION_LOOKBACK_RETURNS,
    MAX_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PAIRWISE_CORRELATION,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_TECHNOLOGY_ETFS,
)
from swing_trading_assistant.providers import (
    AlphaVantageEarningsCalendarCache,
    AlphaVantageEarningsClient,
    AlphaVantageEarningsEvent,
    AlphaVantageError,
    MassiveClient,
    MassiveError,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaMarketDataClient,
)
from swing_trading_assistant.strategy.champion_v1.identity import (
    CODE_HASH as CHAMPION_CODE_HASH,
)
from swing_trading_assistant.strategy.champion_v1.identity import (
    STRATEGY_ID as CHAMPION_STRATEGY_ID,
)
from swing_trading_assistant.strategy.champion_v1.models import (
    PARAMETER_SCHEMA_VERSION,
    TrendPullbackParameters,
)
from swing_trading_assistant.worker import (
    PaperCyclePreflight,
    PaperExecutionWork,
    PaperExitObservationSource,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    PaperRecoveryBatch,
    PaperRuntimeSafety,
    PaperWorkerRuntime,
)
from swing_trading_assistant.workflows import (
    JournaledDispatch,
    PaperBootstrapStatus,
    PaperBootstrapWorkflow,
    PaperExecutionWorkflow,
    PaperExitApplicationWorkflow,
    activation_observation_from_alpaca,
)
from swing_trading_assistant.workflows.event_eligibility import (
    earnings_calendar_from_alpha_vantage,
    evaluate_event_eligibility,
    instrument_event_profile_from_massive,
)
from swing_trading_assistant.workflows.paper_execution import ActivationQuoteSource

_RECENT_ORDER_LOOKBACK = timedelta(days=7)
_EVENT_CALENDAR_LOOKAHEAD = timedelta(days=14)
_NEW_YORK = ZoneInfo("America/New_York")
_CHAMPION_PORTFOLIO = "CHAMPION_PAPER"
_CHAMPION_POLICY_VERSION = CHAMPION_PORTFOLIO_POLICY_VERSION
# The execution lineage must cover the same complete history persisted and
# signed by Champion planning. Strategy calculations use the latest 210 bars,
# but Core admission and the evaluation envelope bind all 252 sessions.
_CHAMPION_BAR_COUNT = 252
_ACTIVE_PLAN_STATES = frozenset(
    {
        "ACTIVE",
        "SUBMITTING",
        "ACKNOWLEDGED",
        "PARTIALLY_FILLED",
        "FILLED",
        "PROTECTED",
    }
)
_TERMINAL_INTENT_STATES = frozenset({"CLOSED", "REJECTED", "EXPIRED", "CANCELED", "QUARANTINED"})
_PLAN_SNAPSHOT_FIELDS = frozenset(
    {
        "strategy_id",
        "strategy_version",
        "portfolio_policy_version",
        "portfolio",
        "symbol",
        "side",
        "effective_regime",
        "portfolio_equity",
        "settled_unreserved_cash",
        "risk_budget",
        "notional_cap",
        "sizing_risk_per_share",
        "quantity",
        "entry_order_type",
        "entry_trigger",
        "maximum_entry",
        "initial_stop",
        "pullback_low",
        "planned_risk",
        "maximum_notional",
        "valid_from",
        "expires_at",
        "exit_lifecycle",
        "setup_key",
        "decision_hash",
        "state",
    }
)
_EVALUATION_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_version",
        "strategy_id",
        "strategy_version",
        "parameter_hash",
        "code_hash",
        "status",
        "effective_regime",
        "research_gate",
        "bar_content_hashes",
        "features",
        "candidate",
        "rejection_reasons",
        "portfolio_selection",
    }
)

CANDIDATE_PLAN_CONTEXT_SQL = """
SELECT plan.id AS trade_plan_id, plan.state AS plan_state,
       plan.decision_hash AS plan_decision_hash,
       plan.decision_snapshot AS plan_snapshot,
       plan.entry_trigger, plan.maximum_entry, plan.initial_stop, plan.quantity,
       plan.valid_from, plan.expires_at, plan.published_at,
       plan.planned_risk, plan.maximum_notional, plan.research_packet_id,
       signal.id AS signal_id, signal.setup_key AS signal_setup_key,
       signal.decision_hash AS signal_decision_hash,
       signal.decision_snapshot AS signal_snapshot,
       signal.signal_session, signal.pivot_session,
       evaluation.decision_hash AS evaluation_decision_hash,
       evaluation.input_hash AS evaluation_input_hash,
       evaluation.status AS evaluation_status,
       evaluation.selected_pivot_session,
       evaluation.decision_snapshot AS evaluation_snapshot,
       evaluation.created_at AS evaluation_created_at,
       feature.input_hash AS feature_input_hash,
       feature.features AS feature_snapshot,
       feature.created_at AS feature_created_at,
       strategy.strategy_id, strategy.version AS strategy_version,
       strategy.id AS strategy_version_id,
       strategy.parameter_hash, strategy.code_hash,
       strategy.status AS strategy_status,
       parameters.schema_version AS parameter_schema_version,
       parameters.family AS parameter_family,
       parameters.parameter_hash AS stored_parameter_hash,
       parameters.parameters AS strategy_parameters,
       authority.action AS authority_action,
       authority.strategy_version_id AS authority_strategy_version_id,
       authority.paper_authority, authority.live_authority,
       instrument.id AS instrument_id, instrument.symbol,
       instrument.asset_type, instrument.currency, instrument.is_active,
       portfolio.id AS portfolio_id, portfolio.portfolio_key,
       portfolio.environment, portfolio.broker, portfolio.execution_mode,
       portfolio.policy_version
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN strategy_evaluations evaluation
  ON evaluation.instrument_id = signal.instrument_id
 AND evaluation.strategy_version_id = signal.strategy_version_id
 AND evaluation.signal_session = signal.signal_session
JOIN feature_snapshots feature
  ON feature.instrument_id = evaluation.instrument_id
 AND feature.strategy_version_id = evaluation.strategy_version_id
 AND feature.signal_session = evaluation.signal_session
JOIN strategy_versions strategy ON strategy.id = signal.strategy_version_id
JOIN strategy_parameter_sets parameters
  ON parameters.strategy_version_id = strategy.id
JOIN LATERAL (
  SELECT activation.action, activation.strategy_version_id,
         activation.paper_authority, activation.live_authority
  FROM paper_strategy_activation_events activation
  ORDER BY activation.occurred_at DESC, activation.id DESC
  LIMIT 1
) authority ON true
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN portfolios portfolio ON portfolio.portfolio_key = plan.portfolio
WHERE plan.decision_hash = :decision_hash
"""

CANDIDATE_ACTIVE_INSTRUMENTS_SQL = """
SELECT id, symbol, asset_type, currency, is_active
FROM instruments
WHERE is_active = true AND asset_type = 'EQUITY_OR_ETF'
ORDER BY symbol, id
"""

CANDIDATE_BAR_LINEAGE_SQL = """
WITH selected_sessions AS (
  SELECT bar.session_date
  FROM daily_bars bar
  WHERE bar.instrument_id = :instrument_id
    AND bar.provider = 'massive'
    AND bar.adjustment_basis = 'split-adjusted-dividend-unadjusted'
    AND bar.session_date <= :signal_session
  ORDER BY bar.session_date DESC
  LIMIT 252
), lineage AS (
  SELECT bar.instrument_id, bar.session_date, bar.raw_content_hash, bar.provider,
         bar.adjustment_basis, bar.provider_timestamp, bar.ingested_at,
         bar.quality_status, bar.is_complete, bar.raw_payload_id
  FROM daily_bars bar
  UNION ALL
  SELECT revision.instrument_id, revision.session_date,
         revision.raw_content_hash, revision.provider,
         revision.adjustment_basis, revision.provider_timestamp,
         revision.observed_at AS ingested_at,
         'VALID' AS quality_status, true AS is_complete,
         revision.raw_payload_id
  FROM daily_bar_revisions revision
)
SELECT lineage.session_date, lineage.raw_content_hash, lineage.provider,
       lineage.adjustment_basis, lineage.provider_timestamp,
       lineage.ingested_at, lineage.quality_status, lineage.is_complete,
       lineage.raw_payload_id,
       session.open_at, session.close_at, session.source AS calendar_source,
       session.calendar_version
FROM lineage
JOIN selected_sessions selected ON selected.session_date = lineage.session_date
JOIN market_sessions session ON session.session_date = lineage.session_date
WHERE lineage.instrument_id = :instrument_id
  AND lineage.provider = 'massive'
  AND lineage.adjustment_basis = 'split-adjusted-dividend-unadjusted'
ORDER BY lineage.session_date DESC, lineage.ingested_at DESC,
         lineage.raw_content_hash
"""

CANDIDATE_LIFECYCLE_SQL = """
SELECT
  count(*) FILTER (WHERE active.id IS NOT NULL) AS active_plan_count,
  count(*) FILTER (
    WHERE active.id IS NOT NULL AND active_instrument.symbol = candidate_instrument.symbol
  ) AS active_same_symbol_count,
  COALESCE(sum(active.planned_risk), 0) AS active_planned_risk,
  COALESCE(sum(active.maximum_notional), 0) AS active_maximum_notional,
  (SELECT count(*) FROM order_intents candidate_intent
   WHERE candidate_intent.trade_plan_id = candidate.id
     AND candidate_intent.purpose = 'ENTRY') AS candidate_intent_count
FROM trade_plans candidate
JOIN signals candidate_signal ON candidate_signal.id = candidate.signal_id
JOIN instruments candidate_instrument
  ON candidate_instrument.id = candidate_signal.instrument_id
LEFT JOIN trade_plans active
  ON active.portfolio = 'CHAMPION_PAPER' AND active.state = 'ACTIVE'
LEFT JOIN signals active_signal ON active_signal.id = active.signal_id
LEFT JOIN instruments active_instrument
  ON active_instrument.id = active_signal.instrument_id
WHERE candidate.decision_hash = :decision_hash
  AND candidate.portfolio = 'CHAMPION_PAPER'
GROUP BY candidate.id, candidate_instrument.symbol
"""

CANDIDATE_BREAKER_CHAIN_SQL = """
SELECT scope_type, scope_key, breaker_type, event_version, state,
       reason_code, event_hash, evidence, occurred_at
FROM circuit_breaker_events
WHERE (scope_type = 'PORTFOLIO' AND scope_key = 'CHAMPION_PAPER')
   OR (scope_type = 'SYSTEM' AND scope_key = 'PAPER_EXECUTION')
ORDER BY scope_type, scope_key, breaker_type, event_version
"""


class PaperWorkerRepository(Protocol):
    def list_pending_entry_plans(
        self, *, now: datetime, limit: int = 25
    ) -> tuple[PendingEntryPlan, ...]: ...

    def list_recoverable_paper_work(
        self, *, limit: int = 100
    ) -> tuple[RecoverablePaperWork, ...]: ...

    def list_known_terminal_recent_orders(
        self,
        *,
        portfolio_id: UUID,
        observed_after: datetime,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownTerminalRecentOrders: ...

    def list_known_open_orders(
        self,
        *,
        portfolio_id: UUID,
        observed_through: datetime,
        limit: int = 500,
    ) -> KnownOpenOrders: ...

    def portfolio_commitment(self, *, portfolio_id: UUID) -> PortfolioCommitment: ...

    def record_pre_entry_checkpoint(
        self,
        draft: PreEntryBrokerCheckpointDraft,
        *,
        freshness_seconds: int = 60,
    ) -> BrokerCheckpointResult: ...

    def claim_triggered_entry_intent(
        self,
        *,
        decision_hash: str,
        checkpoint_id: UUID,
        known_terminal_recent_orders_snapshot_hash: str,
        recent_order_semantic_snapshot_hash: str,
        known_open_orders_snapshot_hash: str,
        portfolio_commitment_snapshot_hash: str,
        activation_evidence_hash: str,
        initial_execution: PaperExecution,
        activated_at: datetime,
        submission_enabled: bool,
        reconciliation_max_age_seconds: int = 60,
    ) -> ClaimedEntryIntent | None: ...

    def cancel_pending_entry_plan(
        self,
        *,
        decision_hash: str,
        reason_codes: tuple[str, ...],
        activation_evidence: Mapping[str, object],
        activation_evidence_hash: str,
        canceled_at: datetime,
    ) -> bool: ...


class PaperExitRecoveryRepository(Protocol):
    """Read-only durable exit recovery boundary used before any new claim."""

    def list_recoverable_exits(self, *, limit: int = 100) -> tuple[RecoverablePaperExit, ...]: ...


@dataclass(frozen=True, slots=True)
class PaperBootstrapInputs:
    """Trusted non-provider facts needed before the bootstrap may read Alpaca."""

    portfolio_id: UUID
    candidate_plan: PaperTradePlan | None = None
    instrument_ids: Mapping[str, UUID] | None = None
    expected_positions: Mapping[UUID, Decimal] | None = None
    portfolio_commitment_snapshot_hash: str | None = None
    market_session_open: bool | None = None
    data_eligible: bool | None = None
    event_eligible: bool | None = None
    research_eligible: bool | None = None
    exposure_eligible: bool | None = None
    kill_switch_engaged: bool = True

    @property
    def complete(self) -> bool:
        required = (
            self.candidate_plan,
            self.instrument_ids,
            self.expected_positions,
            self.portfolio_commitment_snapshot_hash,
            self.market_session_open,
            self.data_eligible,
            self.event_eligible,
            self.research_eligible,
            self.exposure_eligible,
        )
        return all(value is not None for value in required)


class PaperBootstrapInputSource(Protocol):
    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None: ...


class PaperCandidateContextSource(Protocol):
    """Supplies non-plan gates and mappings; unavailable facts return None."""

    def inputs_for_candidate(
        self, *, plan: PaperTradePlan, now: datetime
    ) -> PaperBootstrapInputs | None: ...


@dataclass(frozen=True, slots=True)
class VerifiedCandidateDatabaseContext:
    """Hash-verified database facts evaluated for one exact plan and instant."""

    portfolio_id: UUID
    decision_hash: str
    symbol: str
    evaluated_at: datetime
    instrument_ids: Mapping[str, UUID]
    instrument_mapping_complete: bool
    expected_positions: Mapping[UUID, Decimal]
    expected_positions_complete: bool
    data_lineage_complete: bool
    data_lineage_fresh: bool
    research_policy_complete: bool
    research_eligible: bool
    exposure_snapshot_complete: bool
    exposure_eligible: bool
    aggregate_breaker_state_complete: bool
    kill_switch_engaged: bool

    def __post_init__(self) -> None:
        _require_aware(self.evaluated_at)
        if not self.decision_hash or not self.symbol:
            raise ValueError("Candidate database identity is incomplete.")
        flags = (
            self.instrument_mapping_complete,
            self.expected_positions_complete,
            self.data_lineage_complete,
            self.data_lineage_fresh,
            self.research_policy_complete,
            self.research_eligible,
            self.exposure_snapshot_complete,
            self.exposure_eligible,
            self.aggregate_breaker_state_complete,
            self.kill_switch_engaged,
        )
        if any(not isinstance(value, bool) for value in flags):
            raise ValueError("Candidate database flags must be boolean.")
        normalized_symbols = tuple(symbol.strip().upper() for symbol in self.instrument_ids)
        if (
            len(normalized_symbols) != len(set(normalized_symbols))
            or any(
                symbol != normalized
                for symbol, normalized in zip(self.instrument_ids, normalized_symbols, strict=True)
            )
            or any(
                not isinstance(value, UUID) or value.int == 0
                for value in self.instrument_ids.values()
            )
        ):
            raise ValueError("Candidate instrument mapping is invalid.")
        mapped_ids = set(self.instrument_ids.values())
        if any(
            not isinstance(instrument_id, UUID)
            or instrument_id not in mapped_ids
            or not quantity.is_finite()
            or quantity < 0
            for instrument_id, quantity in self.expected_positions.items()
        ):
            raise ValueError("Candidate expected positions are invalid.")


class CandidateDatabaseContextSource(Protocol):
    def candidate_context(
        self, *, decision_hash: str, symbol: str, evaluated_at: datetime
    ) -> VerifiedCandidateDatabaseContext | None: ...


class PortfolioCommitmentSource(Protocol):
    def portfolio_commitment(self, *, portfolio_id: UUID) -> PortfolioCommitment: ...


class PostgresCandidateDatabaseContextSource:
    """Verify one candidate from a single repeatable-read PostgreSQL snapshot."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def candidate_context(
        self, *, decision_hash: str, symbol: str, evaluated_at: datetime
    ) -> VerifiedCandidateDatabaseContext | None:
        _require_aware(evaluated_at)
        if not _valid_hash(decision_hash) or symbol != symbol.strip().upper() or not symbol:
            return None
        try:
            with self._factory.begin() as session:
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                plan_rows = tuple(
                    session.execute(
                        text(CANDIDATE_PLAN_CONTEXT_SQL),
                        {"decision_hash": decision_hash},
                    )
                    .mappings()
                    .all()
                )
                if len(plan_rows) != 1:
                    return None
                plan_row = plan_rows[0]
                instrument_rows = tuple(
                    session.execute(text(CANDIDATE_ACTIVE_INSTRUMENTS_SQL)).mappings().all()
                )
                bar_rows = tuple(
                    session.execute(
                        text(CANDIDATE_BAR_LINEAGE_SQL),
                        {
                            "instrument_id": plan_row["instrument_id"],
                            "signal_session": plan_row["signal_session"],
                        },
                    )
                    .mappings()
                    .all()
                )
                lifecycle_rows = tuple(
                    session.execute(
                        text(CANDIDATE_LIFECYCLE_SQL),
                        {"decision_hash": decision_hash},
                    )
                    .mappings()
                    .all()
                )
                breaker_rows = tuple(
                    session.execute(text(CANDIDATE_BREAKER_CHAIN_SQL)).mappings().all()
                )
        except Exception:
            return None
        if len(lifecycle_rows) != 1:
            return None
        return _candidate_context_from_rows(
            decision_hash=decision_hash,
            symbol=symbol,
            evaluated_at=evaluated_at,
            plan=plan_row,
            instruments=instrument_rows,
            bars=bar_rows,
            lifecycle=lifecycle_rows[0],
            breakers=breaker_rows,
        )


@dataclass(frozen=True, slots=True)
class VerifiedCandidateProviderContext:
    symbol: str
    observed_at: datetime
    complete: bool
    market_session_open: bool
    event_eligible: bool

    def __post_init__(self) -> None:
        _require_aware(self.observed_at)
        if not self.symbol or any(
            not isinstance(value, bool)
            for value in (self.complete, self.market_session_open, self.event_eligible)
        ):
            raise ValueError("Candidate provider context is invalid.")


class CandidateCalendarSource(Protocol):
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]: ...


class CandidateProfileSource(Protocol):
    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile: ...


class CandidateEarningsSource(Protocol):
    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[AlphaVantageEarningsEvent, ...]: ...


class ProviderPaperCandidateContextSource:
    """Derive session and event gates only from typed provider responses."""

    def __init__(
        self,
        *,
        calendar: CandidateCalendarSource,
        profiles: CandidateProfileSource,
        earnings: CandidateEarningsSource,
    ) -> None:
        self._calendar = calendar
        self._profiles = profiles
        self._earnings = earnings

    def context_for_candidate(
        self, *, plan: PaperTradePlan, now: datetime
    ) -> VerifiedCandidateProviderContext | None:
        _require_aware(now)
        symbol = plan.symbol.strip().upper()
        try:
            sessions = normalize_market_calendar(
                self._calendar.calendar(
                    (now - timedelta(days=1)).date(),
                    (now + _EVENT_CALENDAR_LOOKAHEAD).date(),
                )
            )
            upcoming = tuple(session for session in sessions if session.close_at >= now)
            if len(upcoming) < 5:
                return None
            provider_profile = self._profiles.ticker_profile(
                symbol, as_of=now.astimezone(_NEW_YORK).date()
            )
            profile = instrument_event_profile_from_massive(
                provider_profile,
                observed_at=now,
            )
            earnings = None
            if provider_profile.ticker_type is not MassiveTickerType.ETF:
                earnings = earnings_calendar_from_alpha_vantage(
                    symbol,
                    self._earnings.earnings_events(
                        symbol,
                        start=upcoming[0].session_date,
                        end=upcoming[4].session_date,
                    ),
                    observed_at=now,
                )
            event = evaluate_event_eligibility(
                symbol=symbol,
                profile=profile,
                earnings=earnings,
                next_sessions=upcoming,
                now=now,
            )
        except (
            AlpacaPaperError,
            AlphaVantageError,
            BarIngestionError,
            MassiveError,
            ValueError,
            TypeError,
        ):
            return None
        return VerifiedCandidateProviderContext(
            symbol=symbol,
            observed_at=now,
            complete=True,
            market_session_open=any(
                session.open_at <= now <= session.close_at for session in sessions
            ),
            event_eligible=event.eligible,
        )


class VerifiedPaperCandidateContextSource:
    """Join exact DB and provider facts without supplying optimistic defaults."""

    def __init__(
        self,
        *,
        database: CandidateDatabaseContextSource,
        provider: ProviderPaperCandidateContextSource,
        commitments: PortfolioCommitmentSource,
    ) -> None:
        self._database = database
        self._provider = provider
        self._commitments = commitments

    def inputs_for_candidate(
        self, *, plan: PaperTradePlan, now: datetime
    ) -> PaperBootstrapInputs | None:
        _require_aware(now)
        database = self._database.candidate_context(
            decision_hash=plan.decision_hash,
            symbol=plan.symbol,
            evaluated_at=now,
        )
        provider = self._provider.context_for_candidate(plan=plan, now=now)
        if database is None or provider is None:
            return None
        commitment = self._commitments.portfolio_commitment(portfolio_id=database.portfolio_id)
        if (
            database.decision_hash != plan.decision_hash
            or database.symbol != plan.symbol
            or database.evaluated_at != now
            or provider.symbol != plan.symbol
            or provider.observed_at != now
            or not provider.complete
            or not database.instrument_mapping_complete
            or not database.data_lineage_complete
            or not database.research_policy_complete
            or not database.exposure_snapshot_complete
            or not database.aggregate_breaker_state_complete
            or not commitment.complete
            or commitment.portfolio_id != database.portfolio_id
            or any(
                instrument_id not in set(database.instrument_ids.values())
                for instrument_id in commitment.positions
            )
        ):
            return None
        return PaperBootstrapInputs(
            portfolio_id=database.portfolio_id,
            candidate_plan=plan,
            instrument_ids=database.instrument_ids,
            expected_positions=commitment.positions,
            portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
            market_session_open=provider.market_session_open,
            data_eligible=database.data_lineage_fresh,
            event_eligible=provider.event_eligible,
            research_eligible=database.research_eligible,
            exposure_eligible=database.exposure_eligible,
            kill_switch_engaged=database.kill_switch_engaged,
        )


class PostgresPendingPlanInputSource:
    """Select the first hash-verified pending plan before creating a checkpoint."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        context: PaperCandidateContextSource,
        limit: int = 25,
    ) -> None:
        if not 1 <= limit <= 1000:
            raise ValueError("Pending-plan limit must be between 1 and 1000.")
        self._repository = repository
        self._context = context
        self._limit = limit

    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None:
        _require_aware(now)
        pending = self._repository.list_pending_entry_plans(now=now, limit=self._limit)
        if not pending:
            return None
        for candidate in pending:
            plan = candidate.paper_trade_plan
            inputs = self._context.inputs_for_candidate(plan=plan, now=now)
            if inputs is not None and inputs.candidate_plan == plan:
                return inputs
        raise PaperRuntimeUnavailable(
            "Pending Paper plans exist but none has a verified execution context."
        )


class PostgresPaperRecoveryAdapter:
    """Consume hydrated durable work and classify every outstanding dispatch."""

    _PURPOSE_KIND = {
        "ENTRY": CommandKind.SUBMIT_ENTRY,
        CommandKind.ENSURE_PROTECTIVE_STOP.value: CommandKind.ENSURE_PROTECTIVE_STOP,
        CommandKind.CANCEL_ENTRY_REMAINDER.value: CommandKind.CANCEL_ENTRY_REMAINDER,
        CommandKind.RECONCILE.value: CommandKind.RECONCILE,
    }

    def __init__(self, repository: PaperWorkerRepository, *, limit: int = 100) -> None:
        if not 1 <= limit <= 1000:
            raise ValueError("Recovery limit must be between 1 and 1000.")
        self._repository = repository
        self._limit = limit

    def recoverable_work(self, *, now: datetime) -> PaperRecoveryBatch:
        _require_aware(now)
        recovered = self._repository.list_recoverable_paper_work(limit=self._limit)
        work_items: list[PaperExecutionWork] = []
        lookup_count = 0
        pending_count = 0
        blocked_count = 0
        for item in recovered:
            entry_dispatches: list[JournaledDispatch] = []
            for dispatch in item.outstanding_dispatches:
                if dispatch.should_dispatch == dispatch.requires_lookup:
                    raise ValueError("Outstanding dispatch has no single safe recovery action.")
                if dispatch.order_intent_id != item.order_intent_id:
                    raise ValueError("Outstanding dispatch belongs to a different execution.")
                if self._PURPOSE_KIND.get(dispatch.purpose) is not dispatch.command.kind:
                    blocked_count += 1
                    continue
                entry_dispatches.append(
                    JournaledDispatch(
                        dispatch_id=str(dispatch.dispatch_id),
                        command=dispatch.command,
                        should_dispatch=dispatch.should_dispatch,
                        intent_persisted=True,
                        outbox_persisted=True,
                        attempt_persisted=True,
                        requires_lookup=dispatch.requires_lookup,
                    )
                )
                if dispatch.requires_lookup:
                    lookup_count += 1
                else:
                    pending_count += 1
            work_items.append(
                PaperExecutionWork(
                    item.plan,
                    item.execution,
                    recovery_dispatches=tuple(entry_dispatches),
                )
            )
        return PaperRecoveryBatch(
            work_items=tuple(work_items),
            outstanding_dispatch_count=lookup_count + pending_count + blocked_count,
            requires_lookup_count=lookup_count,
            pending_dispatch_count=pending_count,
            blocked_dispatch_count=blocked_count,
        )


class PostgresPaperExitRecoveryAdapter:
    """Project verified Postgres exit rows onto the supervisor's narrow work type."""

    def __init__(self, repository: PaperExitRecoveryRepository, *, limit: int = 100) -> None:
        if not 1 <= limit <= 1000:
            raise ValueError("Exit recovery limit must be between 1 and 1000.")
        self._repository = repository
        self._limit = limit

    def recoverable_exit_work(self, *, now: datetime) -> PaperExitRecoveryBatch:
        _require_aware(now)
        recovered = self._repository.list_recoverable_exits(limit=self._limit)
        return PaperExitRecoveryBatch(
            work_items=tuple(_paper_exit_recovery_work(item) for item in recovered)
        )


class PostgresPaperPreflightAdapter:
    """Read broker bootstrap truth and persist one correlated checkpoint."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        bootstrap: PaperBootstrapWorkflow,
        inputs: PaperBootstrapInputSource,
        freshness_seconds: int = 60,
    ) -> None:
        if not 1 <= freshness_seconds <= 300:
            raise ValueError("Freshness must be between 1 and 300 seconds.")
        self._repository = repository
        self._bootstrap = bootstrap
        self._inputs = inputs
        self._freshness_seconds = freshness_seconds

    def run_preflight(self, *, now: datetime) -> PaperCyclePreflight:
        _require_aware(now)
        inputs = self._inputs.inputs_for_cycle(now=now)
        if inputs is None:
            return PaperCyclePreflight(
                kill_switch_engaged=False,
                reason_codes=("NO_PENDING_PLAN",),
            )
        if not inputs.complete:
            return PaperCyclePreflight(reason_codes=("PREFLIGHT_INPUT_INCOMPLETE",))

        plan = inputs.candidate_plan
        instrument_ids = inputs.instrument_ids
        expected_positions = inputs.expected_positions
        assert plan is not None
        assert instrument_ids is not None
        assert expected_positions is not None
        assert inputs.market_session_open is not None
        assert inputs.data_eligible is not None
        assert inputs.event_eligible is not None
        assert inputs.research_eligible is not None
        assert inputs.exposure_eligible is not None

        # Entry reconciliation is intentionally skipped outside the market
        # session. Exit recovery/supervision has already run before preflight;
        # reporting only the closed-session fact prevents unobserved default
        # account/checkpoint fields from masquerading as an operational outage.
        if not inputs.market_session_open:
            reasons = ["MARKET_SESSION_CLOSED"]
            if inputs.kill_switch_engaged:
                reasons.append("KILL_SWITCH_ENGAGED")
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=False,
                kill_switch_engaged=inputs.kill_switch_engaged,
                reason_codes=tuple(reasons),
            )

        if not all(
            (
                inputs.market_session_open,
                inputs.data_eligible,
                inputs.event_eligible,
                inputs.research_eligible,
                inputs.exposure_eligible,
                not inputs.kill_switch_engaged,
            )
        ):
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=inputs.market_session_open,
                data_eligible=inputs.data_eligible,
                event_eligible=inputs.event_eligible,
                research_eligible=inputs.research_eligible,
                exposure_eligible=inputs.exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
            )

        known_after = now - _RECENT_ORDER_LOOKBACK
        known_orders = self._repository.list_known_terminal_recent_orders(
            portfolio_id=inputs.portfolio_id,
            observed_after=known_after,
            observed_through=now,
            limit=500,
        )
        if not known_orders.complete:
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=inputs.market_session_open,
                data_eligible=inputs.data_eligible,
                event_eligible=inputs.event_eligible,
                research_eligible=inputs.research_eligible,
                exposure_eligible=inputs.exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
            )
        known_open_orders = self._repository.list_known_open_orders(
            portfolio_id=inputs.portfolio_id,
            observed_through=now,
            limit=500,
        )
        if not known_open_orders.complete:
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=inputs.market_session_open,
                data_eligible=inputs.data_eligible,
                event_eligible=inputs.event_eligible,
                research_eligible=inputs.research_eligible,
                exposure_eligible=inputs.exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
            )
        inverse_instruments = {
            instrument_id: symbol for symbol, instrument_id in instrument_ids.items()
        }
        if len(inverse_instruments) != len(instrument_ids) or any(
            instrument_id not in inverse_instruments for instrument_id in expected_positions
        ):
            return PaperCyclePreflight(candidate_plan=plan)
        expected_symbols = {
            inverse_instruments[instrument_id]: quantity
            for instrument_id, quantity in expected_positions.items()
        }
        report = self._bootstrap.inspect(
            observed_at=now,
            expected_positions=expected_symbols,
            known_open_orders=known_open_orders.identities,
            known_terminal_recent_orders=known_orders.identities,
        )
        recent_identities = tuple(
            sorted(
                (
                    PaperOrderSemanticIdentity.from_order(order)
                    for order in report.snapshot.recent_orders
                    if order.client_order_id not in frozenset(known_open_orders.client_order_ids)
                ),
                key=lambda identity: identity.client_order_id,
            )
        )
        recent_semantic_hash = canonical_hash(
            {
                "broker": "ALPACA_PAPER",
                "broker_observed_at": report.snapshot.observed_at,
                "orders": tuple(identity.as_snapshot() for identity in recent_identities),
            }
        )
        account = report.snapshot.account
        if account is None:
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=inputs.market_session_open,
                data_eligible=inputs.data_eligible,
                event_eligible=inputs.event_eligible,
                research_eligible=inputs.research_eligible,
                exposure_eligible=inputs.exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
            )

        positions = _position_lines(report.snapshot.positions, instrument_ids)
        if positions is None:
            return PaperCyclePreflight(
                account=account,
                candidate_plan=plan,
                account_complete=report.snapshot.account_read_complete,
                account_eligible=report.account_policy_eligible,
                market_session_open=inputs.market_session_open,
                broker_observed_at=report.snapshot.observed_at,
                data_eligible=inputs.data_eligible,
                event_eligible=inputs.event_eligible,
                research_eligible=inputs.research_eligible,
                exposure_eligible=inputs.exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
            )

        checkpoint = self._repository.record_pre_entry_checkpoint(
            PreEntryBrokerCheckpointDraft(
                portfolio_id=inputs.portfolio_id,
                broker="ALPACA_PAPER",
                account_status=account.status,
                currency=account.currency,
                cash=account.cash,
                equity=account.equity,
                non_marginable_buying_power=account.non_marginable_buying_power,
                trading_blocked=account.trading_blocked,
                account_blocked=account.account_blocked,
                trade_suspended_by_user=account.trade_suspended_by_user,
                account_is_complete=report.snapshot.account_read_complete,
                positions_are_complete=report.snapshot.positions_read_complete,
                open_orders_are_complete=(
                    report.snapshot.open_orders_read_complete
                    and report.snapshot.open_orders_page_complete
                ),
                recent_orders_are_complete=(
                    report.snapshot.recent_orders_read_complete
                    and report.snapshot.recent_orders_page_complete
                ),
                positions=positions,
                expected_positions=expected_positions,
                open_order_client_ids=tuple(
                    order.client_order_id for order in report.snapshot.open_orders
                ),
                recent_order_client_ids=tuple(
                    identity.client_order_id for identity in recent_identities
                ),
                known_terminal_recent_order_client_ids=known_orders.client_order_ids,
                known_terminal_recent_orders_are_complete=known_orders.complete,
                known_terminal_recent_orders_snapshot_hash=known_orders.snapshot_hash,
                known_terminal_recent_orders_observed_after=known_after,
                known_terminal_recent_orders_observed_through=now,
                recent_order_semantic_identities=recent_identities,
                recent_order_semantic_snapshot_hash=recent_semantic_hash,
                known_open_order_semantic_identities=known_open_orders.identities,
                known_open_orders_are_complete=known_open_orders.complete,
                known_open_orders_snapshot_hash=known_open_orders.snapshot_hash,
                portfolio_commitment_snapshot_hash=(inputs.portfolio_commitment_snapshot_hash),
                required_notional=plan.maximum_notional,
                broker_observed_at=report.snapshot.observed_at,
                recorded_at=now,
                idempotency_key=(
                    "paper-pre-entry:"
                    + canonical_hash(
                        {
                            "decision_hash": plan.decision_hash,
                            "observed_at": now,
                            "known_open_orders_snapshot_hash": (known_open_orders.snapshot_hash),
                            "portfolio_commitment_snapshot_hash": (
                                inputs.portfolio_commitment_snapshot_hash
                            ),
                        }
                    )
                ),
            ),
            freshness_seconds=self._freshness_seconds,
        )
        checkpoint_clear = (
            report.status is PaperBootstrapStatus.CLEAR
            and report.clean
            and checkpoint.status == "CLEAR"
            and checkpoint.known_terminal_recent_orders_snapshot_hash == known_orders.snapshot_hash
            and checkpoint.recent_order_semantic_snapshot_hash == recent_semantic_hash
            and checkpoint.known_open_orders_snapshot_hash == known_open_orders.snapshot_hash
            and checkpoint.portfolio_commitment_snapshot_hash
            == inputs.portfolio_commitment_snapshot_hash
        )
        cash_eligible = (
            account.cash >= plan.maximum_notional
            and account.non_marginable_buying_power >= plan.maximum_notional
        )
        return PaperCyclePreflight(
            account=account,
            candidate_plan=plan,
            account_complete=report.snapshot.account_read_complete,
            account_eligible=report.account_policy_eligible,
            market_session_open=inputs.market_session_open,
            reconciliation_complete=True,
            reconciliation_clear=(
                checkpoint.status == "CLEAR"
                and checkpoint.known_terminal_recent_orders_snapshot_hash
                == known_orders.snapshot_hash
                and checkpoint.recent_order_semantic_snapshot_hash == recent_semantic_hash
                and checkpoint.known_open_orders_snapshot_hash == known_open_orders.snapshot_hash
                and checkpoint.portfolio_commitment_snapshot_hash
                == inputs.portfolio_commitment_snapshot_hash
            ),
            bootstrap_clear=checkpoint_clear,
            broker_observed_at=report.snapshot.observed_at,
            checkpoint_id=checkpoint.checkpoint_id,
            known_terminal_recent_orders_snapshot_hash=known_orders.snapshot_hash,
            recent_order_semantic_snapshot_hash=recent_semantic_hash,
            known_open_orders_snapshot_hash=known_open_orders.snapshot_hash,
            portfolio_commitment_snapshot_hash=(inputs.portfolio_commitment_snapshot_hash),
            data_eligible=inputs.data_eligible,
            event_eligible=inputs.event_eligible,
            research_eligible=inputs.research_eligible,
            cash_eligible=cash_eligible,
            exposure_eligible=inputs.exposure_eligible,
            broker_policy_eligible=report.account_policy_eligible,
            kill_switch_engaged=inputs.kill_switch_engaged,
        )


class PostgresTriggeredClaimAdapter:
    """Evaluate one exact activation observation before the exact durable claim."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        quote_source: ActivationQuoteSource,
        reconciliation_max_age_seconds: int = 60,
    ) -> None:
        if not 1 <= reconciliation_max_age_seconds <= 300:
            raise ValueError("Reconciliation age must be between 1 and 300 seconds.")
        self._repository = repository
        self._quote_source = quote_source
        self._reconciliation_max_age_seconds = reconciliation_max_age_seconds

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
    ) -> PaperExecutionWork | None:
        _require_aware(now)
        if not submission_enabled or not _account_allows_plan(account, candidate_plan):
            return None
        snapshot = self._quote_source.activation_snapshot(candidate_plan.symbol)
        observation = activation_observation_from_alpaca(
            snapshot,
            observed_at=now,
            regular_session_open=regular_session_open,
        )
        execution = new_paper_execution(candidate_plan)
        eligibility = check_plan_eligibility(
            plan=candidate_plan,
            execution=execution,
            gates=gates,
            approval=approval,
            observation=observation,
            now=now,
        )
        evidence = _activation_evidence(candidate_plan, snapshot, now)
        evidence_hash = canonical_hash(evidence)
        if eligibility.outcome is EligibilityOutcome.CANCEL_PERMANENTLY:
            self._repository.cancel_pending_entry_plan(
                decision_hash=candidate_plan.decision_hash,
                reason_codes=eligibility.reasons,
                activation_evidence=evidence,
                activation_evidence_hash=evidence_hash,
                canceled_at=now,
            )
            return None
        if eligibility.outcome is not EligibilityOutcome.ELIGIBLE:
            return None
        claimed = self._repository.claim_triggered_entry_intent(
            decision_hash=candidate_plan.decision_hash,
            checkpoint_id=checkpoint_id,
            known_terminal_recent_orders_snapshot_hash=(known_terminal_recent_orders_snapshot_hash),
            recent_order_semantic_snapshot_hash=recent_order_semantic_snapshot_hash,
            known_open_orders_snapshot_hash=known_open_orders_snapshot_hash,
            portfolio_commitment_snapshot_hash=portfolio_commitment_snapshot_hash,
            activation_evidence_hash=evidence_hash,
            initial_execution=execution,
            activated_at=now,
            submission_enabled=submission_enabled,
            reconciliation_max_age_seconds=self._reconciliation_max_age_seconds,
        )
        if claimed is None:
            return None
        _validate_claim(claimed, candidate_plan, checkpoint_id, execution)
        return PaperExecutionWork(
            claimed.paper_trade_plan,
            execution,
            activation_observation=observation,
        )


class PaperRuntimeUnavailable(RuntimeError):
    """A required verified Paper dependency has no concrete implementation."""


class CandidateDatabaseContextBuilder(Protocol):
    def __call__(self, factory: sessionmaker[Session]) -> CandidateDatabaseContextSource: ...


class ExitObservationSourceBuilder(Protocol):
    def __call__(
        self,
        factory: sessionmaker[Session],
        broker: AlpacaPaperClient,
        market_data: AlpacaMarketDataClient,
        market_history: MassiveClient,
        earnings: AlphaVantageEarningsClient,
    ) -> PaperExitObservationSource: ...


class AlpacaPaperClientBuilder(Protocol):
    def __call__(
        self,
        key_id: str,
        secret: str,
        base_url: str,
        *,
        order_submission_enabled: bool,
    ) -> AlpacaPaperClient: ...


class AlpacaMarketDataClientBuilder(Protocol):
    def __call__(
        self,
        key_id: str,
        secret: str,
        base_url: str,
        *,
        feed: str,
    ) -> AlpacaMarketDataClient: ...


class MassiveClientBuilder(Protocol):
    def __call__(self, api_key: str, base_url: str) -> MassiveClient: ...


class AlphaVantageClientBuilder(Protocol):
    def __call__(self, api_key: str, base_url: str) -> AlphaVantageEarningsClient: ...


class PostgresPaperRuntimeFactory:
    """Compose one cycle from shared durable and provider dependencies.

    The default supplies verified PostgreSQL candidate and typed exit-observation
    readers. Runtime construction still requires every explicit Paper gate.
    """

    def __init__(
        self,
        *,
        candidate_database_builder: CandidateDatabaseContextBuilder | None = (
            PostgresCandidateDatabaseContextSource
        ),
        exit_observation_builder: ExitObservationSourceBuilder | None = (
            PostgresPaperExitObservationSource
        ),
        session_factory_builder: Callable[
            [Settings], sessionmaker[Session]
        ] = build_session_factory,
        alpaca_builder: AlpacaPaperClientBuilder = AlpacaPaperClient,
        market_data_builder: AlpacaMarketDataClientBuilder = AlpacaMarketDataClient,
        massive_builder: MassiveClientBuilder = MassiveClient,
        alpha_vantage_builder: AlphaVantageClientBuilder = AlphaVantageEarningsClient,
        alpha_vantage_cache: AlphaVantageEarningsCalendarCache | None = None,
        exit_slow_cache: PaperExitSlowFactsCache | None = None,
    ) -> None:
        self._candidate_database_builder = candidate_database_builder
        self._exit_observation_builder = exit_observation_builder
        self._session_factory_builder = session_factory_builder
        self._alpaca_builder = alpaca_builder
        self._market_data_builder = market_data_builder
        self._massive_builder = massive_builder
        self._alpha_vantage_builder = alpha_vantage_builder
        self._alpha_vantage_cache = alpha_vantage_cache or AlphaVantageEarningsCalendarCache()
        self._exit_slow_cache = exit_slow_cache or PaperExitSlowFactsCache()

    def create_paper(
        self, settings: Settings, *, order_submission_enabled: bool
    ) -> PaperWorkerRuntime:
        settings.validate()
        if not isinstance(order_submission_enabled, bool) or (
            order_submission_enabled != settings.paper_order_submission_enabled
        ):
            raise ConfigurationError(
                "Paper broker arm must exactly match the validated submission flag."
            )
        if (
            settings.app_env != "paper"
            or not settings.provider_connectivity_enabled
            or not order_submission_enabled
            or settings.live_execution_enabled
        ):
            raise ConfigurationError("Concrete Paper runtime gates are not open.")
        if self._candidate_database_builder is None:
            raise PaperRuntimeUnavailable(
                "Verified candidate database context source is unavailable."
            )
        if self._exit_observation_builder is None:
            raise PaperRuntimeUnavailable("Typed Paper exit observation source is unavailable.")
        assert settings.alpaca_paper_api_key
        assert settings.alpaca_paper_api_secret
        assert settings.massive_api_key
        assert settings.alpha_vantage_api_key

        factory = self._session_factory_builder(settings)
        alpaca: AlpacaPaperClient | None = None
        market_data: AlpacaMarketDataClient | None = None
        massive: MassiveClient | None = None
        alpha_vantage: AlphaVantageEarningsClient | None = None
        try:
            candidate_database = self._candidate_database_builder(factory)
            alpaca = self._alpaca_builder(
                settings.alpaca_paper_api_key,
                settings.alpaca_paper_api_secret,
                settings.alpaca_trading_base_url,
                order_submission_enabled=order_submission_enabled,
            )
            market_data = self._market_data_builder(
                settings.alpaca_paper_api_key,
                settings.alpaca_paper_api_secret,
                settings.alpaca_market_data_base_url,
                feed=settings.alpaca_market_data_feed,
            )
            massive = self._massive_builder(settings.massive_api_key, settings.massive_base_url)
            if self._alpha_vantage_builder is AlphaVantageEarningsClient:
                alpha_vantage = AlphaVantageEarningsClient(
                    settings.alpha_vantage_api_key,
                    settings.alpha_vantage_base_url,
                    cache=self._alpha_vantage_cache,
                )
            else:
                alpha_vantage = self._alpha_vantage_builder(
                    settings.alpha_vantage_api_key,
                    settings.alpha_vantage_base_url,
                )
            repository = PostgresPaperExecutionRepository(factory)
            entry_journal = PostgresPaperExecutionJournal(factory)
            exit_journal = PostgresPaperExitJournal(factory)
            provider_context = ProviderPaperCandidateContextSource(
                calendar=alpaca,
                profiles=massive,
                earnings=alpha_vantage,
            )
            context = VerifiedPaperCandidateContextSource(
                database=candidate_database,
                provider=provider_context,
                commitments=repository,
            )
            pending = PostgresPendingPlanInputSource(
                repository=repository,
                context=context,
            )
            exit_observations: PaperExitObservationSource
            if self._exit_observation_builder is PostgresPaperExitObservationSource:
                exit_observations = PostgresPaperExitObservationSource(
                    factory,
                    alpaca,
                    market_data,
                    massive,
                    alpha_vantage,
                    slow_cache=self._exit_slow_cache,
                )
            else:
                exit_observations = self._exit_observation_builder(
                    factory,
                    alpaca,
                    market_data,
                    massive,
                    alpha_vantage,
                )
            runtime = PaperWorkerRuntime(
                preflight=PostgresPaperPreflightAdapter(
                    repository=repository,
                    bootstrap=PaperBootstrapWorkflow(alpaca),
                    inputs=pending,
                ),
                recovery=PostgresPaperRecoveryAdapter(repository),
                claims=PostgresTriggeredClaimAdapter(
                    repository=repository,
                    quote_source=market_data,
                ),
                execution_workflow=PaperExecutionWorkflow(
                    journal=entry_journal,
                    quote_source=market_data,
                    broker=alpaca,
                ),
                exit_recovery=PostgresPaperExitRecoveryAdapter(exit_journal),
                exit_observations=exit_observations,
                exit_application_workflow=PaperExitApplicationWorkflow(
                    journal=exit_journal,
                    broker=alpaca,
                ),
                exit_initializer=exit_journal,
                safety=POSTGRES_SUPERVISOR_SAFETY,
                close_callback=lambda: _close_paper_resources(
                    factory, alpaca, market_data, massive, alpha_vantage
                ),
            )
        except Exception:
            _close_paper_resources(factory, alpaca, market_data, massive, alpha_vantage)
            raise
        return runtime


# These capabilities describe an assembly that supplies the required typed exit
# observation source and journal initializer alongside these Postgres adapters.
# The worker also checks those objects are present. This constant never arms or
# constructs a broker client or opens any execution gate.
POSTGRES_SUPERVISOR_SAFETY = PaperRuntimeSafety(
    recovery_hydrates_latest_execution=True,
    recovery_hydrates_outstanding_dispatches=True,
    ambiguous_submissions_lookup_first=True,
    exit_recovery_hydrates_latest_state=True,
    exit_recovery_hydrates_full_action_chain=True,
    exit_observation_source_is_typed=True,
    entry_exit_initialized_before_mutation=True,
    atomic_bootstrap_checkpoint=True,
    trigger_evaluated_before_claim=True,
    portfolio_claim_is_atomic=True,
)


def _candidate_context_from_rows(
    *,
    decision_hash: str,
    symbol: str,
    evaluated_at: datetime,
    plan: RowMapping,
    instruments: tuple[RowMapping, ...],
    bars: tuple[RowMapping, ...],
    lifecycle: RowMapping,
    breakers: tuple[RowMapping, ...],
) -> VerifiedCandidateDatabaseContext | None:
    try:
        plan_snapshot = _object_mapping(plan["plan_snapshot"])
        evaluation_snapshot = _object_mapping(plan["evaluation_snapshot"])
        if set(plan_snapshot) != _PLAN_SNAPSHOT_FIELDS or (
            set(evaluation_snapshot) != _EVALUATION_SNAPSHOT_FIELDS
        ):
            return None
        if not _plan_identity_is_verified(
            decision_hash=decision_hash,
            symbol=symbol,
            evaluated_at=evaluated_at,
            row=plan,
            snapshot=plan_snapshot,
        ):
            return None
        if not _evaluation_identity_is_verified(plan, plan_snapshot, evaluation_snapshot):
            return None
        instrument_ids = _verified_instrument_mapping(
            rows=instruments,
            candidate_symbol=symbol,
            candidate_instrument_id=plan["instrument_id"],
        )
        if instrument_ids is None:
            return None
        if not _bar_lineage_is_verified(plan, evaluation_snapshot, bars):
            return None
        lifecycle_clear = _lifecycle_allows_candidate(lifecycle, plan_snapshot)
        breaker_complete, kill_switch_engaged = _verified_breaker_state(breakers, evaluated_at)
        if not breaker_complete:
            return None

        research_gate = evaluation_snapshot["research_gate"]
        research_complete = research_gate == "NOT_REQUIRED_RESEARCH_DISABLED"
        research_eligible = research_complete and plan["research_packet_id"] is None
        exposure_eligible = lifecycle_clear and _plan_exposure_is_eligible(plan_snapshot)
        valid_from = _snapshot_datetime(plan_snapshot["valid_from"])
        expires_at = _snapshot_datetime(plan_snapshot["expires_at"])
        data_fresh = valid_from <= evaluated_at < expires_at
        return VerifiedCandidateDatabaseContext(
            portfolio_id=_uuid(plan["portfolio_id"]),
            decision_hash=decision_hash,
            symbol=symbol,
            evaluated_at=evaluated_at,
            instrument_ids=instrument_ids,
            instrument_mapping_complete=True,
            expected_positions={},
            expected_positions_complete=True,
            data_lineage_complete=True,
            data_lineage_fresh=data_fresh,
            research_policy_complete=research_complete,
            research_eligible=research_eligible,
            exposure_snapshot_complete=lifecycle_clear,
            exposure_eligible=exposure_eligible,
            aggregate_breaker_state_complete=True,
            kill_switch_engaged=kill_switch_engaged,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _plan_identity_is_verified(
    *,
    decision_hash: str,
    symbol: str,
    evaluated_at: datetime,
    row: RowMapping,
    snapshot: Mapping[str, object],
) -> bool:
    if (
        row["plan_decision_hash"] != decision_hash
        or snapshot["decision_hash"] != decision_hash
        or snapshot["symbol"] != symbol
        or row["symbol"] != symbol
        or snapshot["portfolio"] != _CHAMPION_PORTFOLIO
        or row["portfolio_key"] != _CHAMPION_PORTFOLIO
        or row["environment"] != "PAPER"
        or row["broker"] != "ALPACA_PAPER"
        or row["execution_mode"] != "JOURNAL_FIRST"
        or row["policy_version"] != _CHAMPION_POLICY_VERSION
        or row["plan_state"] != "PUBLISHED_NO_SUBMISSION"
        or snapshot["state"] != row["plan_state"]
        or snapshot["side"] != "BUY_LONG"
        or snapshot["entry_order_type"] != "BOUNDED_MARKETABLE_LIMIT"
        or row["asset_type"] != "EQUITY_OR_ETF"
        or row["currency"] != "USD"
        or row["is_active"] is not True
    ):
        return False
    decision_input = {
        key: value
        for key, value in snapshot.items()
        if key
        not in {
            "decision_hash",
            "state",
            "pullback_low",
            "planned_risk",
            "maximum_notional",
        }
    }
    if canonical_hash(decision_input) != decision_hash:
        return False
    valid_from = _snapshot_datetime(snapshot["valid_from"])
    expires_at = _snapshot_datetime(snapshot["expires_at"])
    published_at = _aware_datetime(row["published_at"])
    if (
        valid_from != _aware_datetime(row["valid_from"])
        or expires_at != _aware_datetime(row["expires_at"])
        or valid_from >= expires_at
        or published_at > evaluated_at
    ):
        return False
    indexed_decimals = (
        ("entry_trigger", "entry_trigger"),
        ("maximum_entry", "maximum_entry"),
        ("initial_stop", "initial_stop"),
        ("planned_risk", "planned_risk"),
        ("maximum_notional", "maximum_notional"),
    )
    if any(
        _finite_decimal(snapshot[snapshot_key]) != _finite_decimal(row[row_key])
        for snapshot_key, row_key in indexed_decimals
    ):
        return False
    quantity = snapshot["quantity"]
    return bool(
        isinstance(quantity, int)
        and not isinstance(quantity, bool)
        and quantity == row["quantity"]
        and quantity >= 2
    )


def _evaluation_identity_is_verified(
    row: RowMapping,
    plan_snapshot: Mapping[str, object],
    evaluation: Mapping[str, object],
) -> bool:
    evaluation_hash = row["evaluation_decision_hash"]
    signal_snapshot = _object_mapping(row["signal_snapshot"])
    candidate = _object_mapping(evaluation["candidate"])
    selection = _object_mapping(evaluation["portfolio_selection"])
    limits = _object_mapping(selection["limits"])
    correlations = _object_mapping(selection["pairwise_correlations"])
    parameters = TrendPullbackParameters.from_mapping(
        _object_mapping(row["strategy_parameters"])
    )
    if (
        not _valid_hash(evaluation_hash)
        or canonical_hash(evaluation) != evaluation_hash
        or row["signal_decision_hash"] != evaluation_hash
        or signal_snapshot != evaluation
        or row["evaluation_status"] != "ACCEPTED"
        or evaluation["status"] != "ACCEPTED"
        or evaluation["schema_version"] != "1.0"
        or evaluation["strategy_id"] != row["strategy_id"]
        or evaluation["strategy_version"] != row["strategy_version"]
        or evaluation["parameter_hash"] != row["parameter_hash"]
        or evaluation["code_hash"] != row["code_hash"]
        or row["strategy_id"] != CHAMPION_STRATEGY_ID
        or row["code_hash"] != CHAMPION_CODE_HASH
        or row["strategy_status"] != "ACTIVE"
        or row["parameter_schema_version"] != PARAMETER_SCHEMA_VERSION
        or row["parameter_family"] != "trend_pullback_v1"
        or row["stored_parameter_hash"] != row["parameter_hash"]
        or parameters.parameter_hash != row["parameter_hash"]
        or row["authority_action"] not in {"BASELINE", "PROMOTED", "ROLLED_BACK"}
        or row["authority_strategy_version_id"] != row["strategy_version_id"]
        or row["paper_authority"] is not True
        or row["live_authority"] is not False
        or plan_snapshot["strategy_id"] != row["strategy_id"]
        or plan_snapshot["strategy_version"] != row["strategy_version"]
        or plan_snapshot["effective_regime"] != evaluation["effective_regime"]
        or plan_snapshot["setup_key"] != row["signal_setup_key"]
        or candidate["signal_session"] != row["signal_session"].isoformat()
        or candidate["pivot_session"] != row["pivot_session"].isoformat()
        or row["selected_pivot_session"] != row["pivot_session"]
        or row["feature_input_hash"] != row["evaluation_input_hash"]
        or row["feature_snapshot"] != evaluation["features"]
        or set(selection)
        != {
            "policy_version",
            "bucket",
            "selected",
            "reason_codes",
            "pairwise_correlations",
            "limits",
        }
        or selection.get("policy_version") != CHAMPION_PORTFOLIO_POLICY_VERSION
        or selection.get("selected") is not True
        or selection.get("reason_codes") != []
        or not isinstance(selection.get("bucket"), str)
        or not selection["bucket"]
        or any(
            not isinstance(symbol, str)
            or symbol != symbol.strip().upper()
            or not isinstance(value, str)
            or not value
            for symbol, value in correlations.items()
        )
        or limits
        != {
            "active_or_pending_positions": MAX_ACTIVE_OR_PENDING_POSITIONS,
            "portfolio_planned_risk_fraction": str(MAX_PORTFOLIO_PLANNED_RISK_FRACTION),
            "portfolio_gross_notional_fraction": str(MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION),
            "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
            "technology_etfs": MAX_TECHNOLOGY_ETFS,
            "correlation_lookback_returns": CORRELATION_LOOKBACK_RETURNS,
            "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
        }
    ):
        return False
    feature_created = _aware_datetime(row["feature_created_at"])
    evaluation_created = _aware_datetime(row["evaluation_created_at"])
    published_at = _aware_datetime(row["published_at"])
    return feature_created <= evaluation_created <= published_at


def _verified_instrument_mapping(
    *,
    rows: tuple[RowMapping, ...],
    candidate_symbol: str,
    candidate_instrument_id: object,
) -> dict[str, UUID] | None:
    mapping: dict[str, UUID] = {}
    for row in rows:
        symbol = row["symbol"]
        if (
            not isinstance(symbol, str)
            or not symbol
            or symbol != symbol.strip().upper()
            or symbol in mapping
            or row["asset_type"] != "EQUITY_OR_ETF"
            or row["currency"] != "USD"
            or row["is_active"] is not True
        ):
            return None
        mapping[symbol] = _uuid(row["id"])
    candidate_id = _uuid(candidate_instrument_id)
    if mapping.get(candidate_symbol) != candidate_id:
        return None
    return mapping


def _bar_lineage_is_verified(
    plan: RowMapping,
    evaluation: Mapping[str, object],
    rows_descending: tuple[RowMapping, ...],
) -> bool:
    expected_raw = evaluation["bar_content_hashes"]
    if not isinstance(expected_raw, list) or len(expected_raw) != _CHAMPION_BAR_COUNT:
        return False
    expected = tuple(expected_raw)
    if any(not _valid_hash(value) for value in expected):
        return False
    sessions_descending = tuple(dict.fromkeys(row["session_date"] for row in rows_descending))
    if len(sessions_descending) != _CHAMPION_BAR_COUNT:
        return False
    ordered_session_dates = tuple(reversed(sessions_descending))
    if (
        ordered_session_dates != tuple(sorted(ordered_session_dates))
        or ordered_session_dates[-1] != plan["signal_session"]
    ):
        return False
    rows_by_identity: dict[tuple[object, str], list[RowMapping]] = {}
    for row in rows_descending:
        rows_by_identity.setdefault((row["session_date"], str(row["raw_content_hash"])), []).append(
            row
        )
    matched_rows: list[RowMapping] = []
    for session_date, expected_hash in zip(ordered_session_dates, expected, strict=True):
        matches = rows_by_identity.get((session_date, expected_hash), [])
        if len(matches) != 1:
            return False
        matched_rows.append(matches[0])
    verified_sessions: list[date] = []
    observed_hashes: list[str] = []
    for row in matched_rows:
        session_date = row["session_date"]
        if not isinstance(session_date, date):
            return False
        verified_sessions.append(session_date)
        observed_hashes.append(str(row["raw_content_hash"]))
        provider_at = _aware_datetime(row["provider_timestamp"])
        ingested_at = _aware_datetime(row["ingested_at"])
        open_at = _aware_datetime(row["open_at"])
        close_at = _aware_datetime(row["close_at"])
        if (
            row["provider"] != "massive"
            or row["adjustment_basis"] != "split-adjusted-dividend-unadjusted"
            or row["quality_status"] != "VALID"
            or row["is_complete"] is not True
            or not isinstance(row["raw_payload_id"], UUID)
            or row["raw_payload_id"].int == 0
            or row["calendar_source"] != "alpaca"
            or not row["calendar_version"]
            or not _valid_hash(row["raw_content_hash"])
            or provider_at > ingested_at
            or open_at >= close_at
            or ingested_at < close_at + timedelta(minutes=20)
            or ingested_at > _aware_datetime(plan["evaluation_created_at"])
        ):
            return False
    if len(verified_sessions) != len(set(verified_sessions)) or tuple(observed_hashes) != expected:
        return False
    input_hash = canonical_hash(
        {
            "bar_content_hashes": list(expected),
            "effective_regime": evaluation["effective_regime"],
            "strategy_id": evaluation["strategy_id"],
            "strategy_version": evaluation["strategy_version"],
        }
    )
    return bool(input_hash == plan["evaluation_input_hash"])


def _lifecycle_allows_candidate(row: RowMapping, plan_snapshot: Mapping[str, object]) -> bool:
    try:
        active_count = _nonnegative_int(row["active_plan_count"])
        same_symbol = _nonnegative_int(row["active_same_symbol_count"])
        candidate_intents = _nonnegative_int(row["candidate_intent_count"])
        active_risk = Decimal(str(row["active_planned_risk"]))
        active_notional = Decimal(str(row["active_maximum_notional"]))
        candidate_risk = Decimal(str(plan_snapshot["planned_risk"]))
        candidate_notional = Decimal(str(plan_snapshot["maximum_notional"]))
        equity = Decimal(str(plan_snapshot["portfolio_equity"]))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False
    values = (active_risk, active_notional, candidate_risk, candidate_notional, equity)
    if any(not value.is_finite() or value < 0 for value in values) or equity <= 0:
        return False
    return all(
        (
            active_count < MAX_ACTIVE_OR_PENDING_POSITIONS,
            same_symbol == 0,
            candidate_intents == 0,
            active_risk + candidate_risk <= equity * MAX_PORTFOLIO_PLANNED_RISK_FRACTION,
            active_notional + candidate_notional <= equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
        )
    )


def _verified_breaker_state(
    rows: tuple[RowMapping, ...], evaluated_at: datetime
) -> tuple[bool, bool]:
    previous_key: tuple[str, str, str] | None = None
    previous_version = 0
    previous_state: str | None = None
    latest: dict[tuple[str, str, str], str] = {}
    for row in rows:
        key = (
            str(row["scope_type"]),
            str(row["scope_key"]),
            str(row["breaker_type"]),
        )
        if (
            key[:2]
            not in {
                ("PORTFOLIO", _CHAMPION_PORTFOLIO),
                ("SYSTEM", "PAPER_EXECUTION"),
            }
            or not key[2]
        ):
            return False, True
        version = _nonnegative_int(row["event_version"])
        if key != previous_key:
            previous_key = key
            previous_version = 0
            previous_state = None
        if version != previous_version + 1:
            return False, True
        state = str(row["state"])
        try:
            validate_circuit_transition(previous_state, state)
        except ValueError:
            return False, True
        evidence = _object_mapping(row["evidence"])
        if (
            not row["reason_code"]
            or canonical_hash(
                {
                    "scope_type": key[0],
                    "scope_key": key[1],
                    "breaker_type": key[2],
                    "state": state,
                    "reason_code": row["reason_code"],
                    "evidence": evidence,
                }
            )
            != row["event_hash"]
            or _aware_datetime(row["occurred_at"]) > evaluated_at
        ):
            return False, True
        latest[key] = state
        previous_version = version
        previous_state = state
    return True, any(state in {"OPEN", "HALF_OPEN"} for state in latest.values())


def _plan_exposure_is_eligible(snapshot: Mapping[str, object]) -> bool:
    maximum_notional = _finite_decimal(snapshot["maximum_notional"])
    notional_cap = _finite_decimal(snapshot["notional_cap"])
    settled_cash = _finite_decimal(snapshot["settled_unreserved_cash"])
    planned_risk = _finite_decimal(snapshot["planned_risk"])
    risk_budget = _finite_decimal(snapshot["risk_budget"])
    portfolio_equity = _finite_decimal(snapshot["portfolio_equity"])
    return bool(
        portfolio_equity > 0
        and maximum_notional > 0
        and planned_risk > 0
        and maximum_notional <= min(notional_cap, settled_cash)
        and planned_risk <= risk_budget
    )


def _object_mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise TypeError("Candidate evidence object is invalid.")
    return value


def _snapshot_datetime(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("Candidate timestamp is invalid.")
    return _aware_datetime(datetime.fromisoformat(value))


def _aware_datetime(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("Candidate timestamp is invalid.")
    _require_aware(value)
    return value


def _finite_decimal(value: object) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Candidate decimal is not finite.")
    return result


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Candidate count is invalid.")
    return value


def _uuid(value: object) -> UUID:
    if not isinstance(value, UUID) or value.int == 0:
        raise ValueError("Candidate UUID is invalid.")
    return value


def _valid_hash(value: object) -> bool:
    return bool(
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _position_lines(
    positions: tuple[AlpacaPaperPosition, ...], instrument_ids: Mapping[str, UUID]
) -> tuple[PositionLine, ...] | None:
    lines: list[PositionLine] = []
    for value in positions:
        instrument_id = instrument_ids.get(value.symbol)
        if instrument_id is None:
            return None
        lines.append(
            PositionLine(
                instrument_id=instrument_id,
                quantity=value.quantity,
                average_entry=value.average_entry_price,
                available_quantity=value.available_quantity,
            )
        )
    return tuple(lines)


def _paper_exit_recovery_work(item: RecoverablePaperExit) -> PaperExitRecoveryWork:
    if item.exit != item.transition.exit:
        raise ValueError("Recovered exit snapshot conflicts with its transition.")
    return PaperExitRecoveryWork(
        plan=item.plan,
        previous_exit=item.previous_exit,
        transition=item.transition,
        dispatches=item.dispatches,
        exit_event_version=item.exit_event_version,
    )


def _account_allows_plan(account: AlpacaPaperAccount, plan: PaperTradePlan) -> bool:
    return bool(
        account.status == "ACTIVE"
        and account.currency == "USD"
        and not account.trading_blocked
        and not account.account_blocked
        and not account.trade_suspended_by_user
        and account.equity.is_finite()
        and account.equity > 0
        and account.cash.is_finite()
        and account.cash >= plan.maximum_notional
        and account.non_marginable_buying_power.is_finite()
        and account.non_marginable_buying_power >= plan.maximum_notional
    )


def _activation_evidence_hash(
    plan: PaperTradePlan, snapshot: AlpacaActivationSnapshot, observed_at: datetime
) -> str:
    return canonical_hash(_activation_evidence(plan, snapshot, observed_at))


def _activation_evidence(
    plan: PaperTradePlan, snapshot: AlpacaActivationSnapshot, observed_at: datetime
) -> dict[str, object]:
    return {
        "plan_decision_hash": plan.decision_hash,
        "source": "ALPACA_MARKET_DATA",
        "symbol": snapshot.symbol,
        "feed": snapshot.feed,
        "bid": str(snapshot.bid),
        "ask": str(snapshot.ask),
        "last_trade": str(snapshot.last_trade),
        "quote_at": snapshot.quote_at.astimezone(UTC).isoformat(),
        "trade_at": snapshot.trade_at.astimezone(UTC).isoformat(),
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "quote_conditions": snapshot.quote_conditions,
        "trade_conditions": snapshot.trade_conditions,
    }


def _validate_claim(
    claimed: ClaimedEntryIntent,
    candidate_plan: PaperTradePlan,
    checkpoint_id: UUID,
    execution: PaperExecution,
) -> None:
    if (
        claimed.plan.checkpoint_id != checkpoint_id
        or claimed.paper_trade_plan != candidate_plan
        or claimed.client_order_id != execution.client_order_id
        or claimed.plan.decision_hash != candidate_plan.decision_hash
    ):
        raise ValueError("Durable triggered claim changed immutable activation identity.")


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Paper worker adapter timestamp must be timezone-aware.")


def _close_paper_resources(
    factory: sessionmaker[Session],
    alpaca: AlpacaPaperClient | None,
    market_data: AlpacaMarketDataClient | None,
    massive: MassiveClient | None,
    alpha_vantage: AlphaVantageEarningsClient | None,
) -> None:
    first_error: Exception | None = None
    for resource in (alpha_vantage, massive, market_data, alpaca):
        if resource is None:
            continue
        try:
            resource.close()
        except Exception as error:  # pragma: no cover - defensive cleanup boundary
            if first_error is None:
                first_error = error
    bind = factory.kw.get("bind")
    dispose = getattr(bind, "dispose", None)
    if callable(dispose):
        try:
            dispose()
        except Exception as error:  # pragma: no cover - defensive cleanup boundary
            if first_error is None:
                first_error = error
    if first_error is not None:
        raise first_error
