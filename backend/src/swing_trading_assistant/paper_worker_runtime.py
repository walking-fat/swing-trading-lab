"""Concrete, fail-closed adapters for the Paper worker supervisor.

These adapters bind the worker's narrow protocols to durable PostgreSQL records,
provider reads, and the read-only Paper bootstrap workflow. Construction remains
strictly gated by the explicit Paper safety settings.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import stale_data
from swing_trading_assistant.brokers import (
    AlpacaPaperAccount,
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPaperPosition,
    PaperOrderSemanticIdentity,
)
from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.entry_window import entry_session_window
from swing_trading_assistant.execution import (
    ApprovalStatus,
    CommandKind,
    EligibilityOutcome,
    ExecutionApproval,
    PaperExecution,
    PaperExecutionGates,
    check_plan_eligibility,
    new_paper_execution,
)
from swing_trading_assistant.execution_starvation import (
    CycleExecutionHealth,
    PlanActivationObservation,
    PlanExecutionEvidenceCollector,
    PostgresExecutionDiagnosticFailureSink,
    PostgresExecutionStarvationAssessor,
    PostgresPlanExecutionBucketSink,
)
from swing_trading_assistant.ingestion import (
    BarIngestionError,
    normalize_market_calendar,
)
from swing_trading_assistant.paper_account_policy import (
    paper_account_policy_reason_codes,
)
from swing_trading_assistant.paper_exit_observation import (
    PaperExitSlowFactsCache,
    PostgresPaperExitObservationSource,
    mandatory_event_exit_from_providers,
)
from swing_trading_assistant.paper_universe import (
    CHAMPION_CANDIDATE_EXCLUSION_POLICY,
    CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS,
    CHAMPION_EXCLUDED_SYMBOL_REASON,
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
    PortfolioPolicyClaimBlocked,
    canonical_hash,
    entry_portfolio_claim_reasons,
    entry_portfolio_policy_reasons,
    validate_circuit_transition,
    verified_unsent_entry_reservation,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    ACCEPTED_PLAN_POLICY_VERSIONS,
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_POSITIONS_PER_SECTOR,
    PortfolioPolicyEvidence,
    claim_limits_policy,
    sizing_policy,
    validate_frozen_sector,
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
    AlpacaMarketDataError,
)
from swing_trading_assistant.sector_classification import SECTOR_CLASSIFICATION_POLICY
from swing_trading_assistant.strategy.cancellation_study_repository import (
    PostgresCancellationStudyRepository,
)
from swing_trading_assistant.strategy.cancellation_study_runtime import QualifiedAndStudyObserver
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
from swing_trading_assistant.strategy.exit_policy import CHAMPION_ACTIVATABLE_EXIT_POLICIES
from swing_trading_assistant.strategy.shadow_challenger import ShadowObservationPlan
from swing_trading_assistant.strategy.shadow_repository import (
    PostgresShadowChallengerRepository,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ProviderShadowIntervalSource,
    ShadowObservationFailedClosed,
    ShadowObservationRunner,
    ShadowPlanCycleContext,
    ShadowWorkerEvidence,
)
from swing_trading_assistant.worker import (
    EntryClaimGateBlocked,
    PaperCyclePreflight,
    PaperExecutionWork,
    PaperExitObservationSource,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    PaperRecoveryBatch,
    PaperRuntimeSafety,
    PaperWorkerRuntime,
)
from swing_trading_assistant.workflows.champion_daily import SAME_SYMBOL_ACTIVE_PLAN
from swing_trading_assistant.workflows.event_eligibility import (
    earnings_calendar_from_alpha_vantage,
    evaluate_event_eligibility,
    instrument_event_profile_from_massive,
)
from swing_trading_assistant.workflows.paper_bootstrap import (
    PaperBootstrapStatus,
    PaperBootstrapWorkflow,
)
from swing_trading_assistant.workflows.paper_execution import (
    ENTRY_FILL_OBSERVATION_READS,
    ActivationQuoteSource,
    JournaledDispatch,
    PaperExecutionWorkflow,
    RejectedProtectiveStopResolver,
    activation_observation_from_alpaca,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    PaperExitApplicationWorkflow,
    PaperExitReplaceBroker,
)

_RECENT_ORDER_LOOKBACK = timedelta(days=7)
_IDLE_RECONCILIATION_MIN_INTERVAL = timedelta(seconds=60)
_PENDING_QUOTE_RECEIVE_MAX_DELAY = timedelta(seconds=60)
# PS-100: account-policy and cash outcomes also make a checkpoint not CLEAR, but
# they are entry gates, not a broker/journal disagreement. Reporting only: the
# entry gate still requires a fully CLEAR checkpoint.
_CHECKPOINT_ACCOUNT_POLICY_CODES = frozenset({
    "ACCOUNT_NOT_ACTIVE", "ACCOUNT_CURRENCY_NOT_USD", "ACCOUNT_TRADING_BLOCKED",
    "ACCOUNT_EQUITY_NOT_POSITIVE", "INSUFFICIENT_CASH",
    "INSUFFICIENT_NON_MARGINABLE_BUYING_POWER",
})
_BOOTSTRAP_ACCOUNT_POLICY_CODES = frozenset({"BROKER_ACCOUNT_POLICY_INELIGIBLE"})
_EVENT_CALENDAR_LOOKAHEAD = timedelta(days=14)
_NEW_YORK = ZoneInfo("America/New_York")
_CHAMPION_PORTFOLIO = "CHAMPION_PAPER"
_CHAMPION_POLICY_VERSION = CHAMPION_PORTFOLIO_POLICY_VERSION
# The execution lineage must cover the same complete history persisted and
# signed by Champion planning. Strategy calculations use the latest 210 bars,
# but Core admission and the evaluation envelope bind all 252 sessions.
_CHAMPION_BAR_COUNT = 252


@runtime_checkable
class BatchActivationQuoteSource(Protocol):
    def activation_snapshots(
        self, symbols: tuple[str, ...]
    ) -> dict[str, AlpacaActivationSnapshot]: ...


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

# Immutable plan contract: a plan is bound to the authority that was active when
# it was published (latest activation at or before `plan.published_at`), never to
# a later activation/promotion/rollback. The latest event still acts as the
# global kill switch (FROZEN / no Paper authority stops new entries).
PLAN_CONTRACT_AUTHORITY_JOINS = """
JOIN LATERAL (
  SELECT activation.action, activation.strategy_version_id,
         activation.paper_authority, activation.live_authority, activation.occurred_at
  FROM paper_strategy_activation_events activation
  WHERE activation.occurred_at <= plan.published_at
  ORDER BY activation.occurred_at DESC, activation.id DESC
  LIMIT 1
) authority ON true
JOIN LATERAL (
  SELECT activation.action, activation.paper_authority, activation.live_authority
  FROM paper_strategy_activation_events activation
  ORDER BY activation.occurred_at DESC, activation.id DESC
  LIMIT 1
) current_authority ON true
"""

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
       authority.occurred_at AS authority_occurred_at,
       current_authority.action AS current_authority_action,
       current_authority.paper_authority AS current_paper_authority,
       current_authority.live_authority AS current_live_authority,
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
""" + PLAN_CONTRACT_AUTHORITY_JOINS + """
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

PAPER_RECONCILIATION_PORTFOLIO_SQL = """
SELECT id, portfolio_key, environment, broker, execution_mode, policy_version
FROM portfolios
WHERE portfolio_key = 'CHAMPION_PAPER'
"""

LATEST_PAPER_RECONCILIATION_CHECKPOINT_SQL = """
SELECT checkpoint.status, checkpoint.broker, checkpoint.broker_observed_at,
       snapshot.is_complete AS position_snapshot_complete,
       snapshot.broker AS position_snapshot_broker,
       snapshot.broker_observed_at AS position_snapshot_observed_at
FROM paper_broker_checkpoints checkpoint
JOIN portfolios portfolio ON portfolio.id = checkpoint.portfolio_id
JOIN paper_position_snapshots snapshot
  ON snapshot.id = checkpoint.position_snapshot_id
 AND snapshot.portfolio_id = checkpoint.portfolio_id
WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
ORDER BY checkpoint.broker_observed_at DESC, checkpoint.id DESC
LIMIT 1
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

    def get_exit(self, decision_hash: str) -> RecoverablePaperExit | None: ...


@dataclass(frozen=True, slots=True)
class PaperBootstrapInputs:
    """Trusted non-provider facts needed before the bootstrap may read Alpaca."""

    portfolio_id: UUID
    candidate_plan: PaperTradePlan | None = None
    instrument_ids: Mapping[str, UUID] | None = None
    expected_positions: Mapping[UUID, Decimal] | None = None
    portfolio_commitment_snapshot_hash: str | None = None
    market_session_open: bool | None = None
    market_session_open_at: datetime | None = None
    market_session_close_at: datetime | None = None
    data_eligible: bool | None = None
    event_eligible: bool | None = None
    research_eligible: bool | None = None
    exposure_eligible: bool | None = None
    kill_switch_engaged: bool = True
    checkpoint_refresh_due: bool = True
    portfolio_commitment_complete: bool = True
    entry_context_unavailable: bool = False
    # The candidate's symbol already has an ACTIVE plan: an entry gate, not a
    # missing context. Such a plan is never an entry candidate this cycle.
    same_symbol_active_plan: bool = False
    # The exact commitment and claim-side policy evidence the atomic claim
    # re-checks; preflight applies the full claim rules with fresh account facts.
    portfolio_commitment: PortfolioCommitment | None = None
    candidate_policy_evidence: PortfolioPolicyEvidence | None = None
    # The candidate's canonical sector frozen at publication (None: legacy plan).
    candidate_policy_sector: str | None = None
    # Account-independent claim-rule violations (bucket, correlation, slots...).
    portfolio_policy_reasons: tuple[str, ...] = ()

    @property
    def checkpoint_complete(self) -> bool:
        required = (
            self.instrument_ids,
            self.expected_positions,
            self.portfolio_commitment_snapshot_hash,
        )
        return (
            isinstance(self.portfolio_id, UUID)
            and self.portfolio_id.int != 0
            and all(value is not None for value in required)
        )

    @property
    def complete(self) -> bool:
        required = (
            self.candidate_plan,
            self.market_session_open,
            self.data_eligible,
            self.event_eligible,
            self.research_eligible,
            self.exposure_eligible,
        )
        return (
            self.checkpoint_complete
            and self.portfolio_commitment_complete
            and all(value is not None for value in required)
        )


class PaperBootstrapInputSource(Protocol):
    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None: ...


class PaperCheckpointRefreshPolicy(Protocol):
    def refresh_due(self, *, now: datetime) -> bool: ...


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
    same_symbol_active_plan: bool = False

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
            self.same_symbol_active_plan,
        )
        if any(not isinstance(value, bool) for value in flags):
            raise ValueError("Candidate database flags must be boolean.")
        if self.same_symbol_active_plan and self.exposure_eligible:
            raise ValueError("A same-symbol ACTIVE plan cannot be exposure eligible.")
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


class PendingPolicyEvidenceSource(Protocol):
    def entry_policy_evidence(self, *, decision_hash: str) -> PortfolioPolicyEvidence | None: ...

    # The plan's frozen canonical sector (None: legacy plan); ValueError when
    # the plan's sector evidence cannot be verified.
    def entry_policy_sector(self, *, decision_hash: str) -> str | None: ...


class PostgresCandidateDatabaseContextSource:
    """Verify one candidate from a single repeatable-read PostgreSQL snapshot."""

    def __init__(self, factory: sessionmaker[Session], *, recovering_entry: bool = False) -> None:
        self._factory = factory
        self._recovering_entry = recovering_entry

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
                if self._recovering_entry and verified_unsent_entry_reservation(
                    session, portfolio_id=plan_row["portfolio_id"],
                    decision_hash=decision_hash, observed_through=evaluated_at,
                ) is None:
                    return None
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
            reserved_entry=self._recovering_entry,
        )


@dataclass(frozen=True, slots=True)
class VerifiedCandidateProviderContext:
    symbol: str
    observed_at: datetime
    complete: bool
    market_session_open: bool
    event_eligible: bool
    market_session_open_at: datetime | None = None
    market_session_close_at: datetime | None = None

    def __post_init__(self) -> None:
        _require_aware(self.observed_at)
        if self.market_session_open:
            if self.market_session_open_at is None or self.market_session_close_at is None:
                raise ValueError("Open market context requires exact session boundaries.")
            _require_aware(self.market_session_open_at)
            _require_aware(self.market_session_close_at)
            if not self.market_session_open_at <= self.observed_at < self.market_session_close_at:
                raise ValueError("Market context is outside its exact session boundaries.")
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
        current_session = next(
            (session for session in sessions if session.open_at <= now < session.close_at),
            None,
        )
        return VerifiedCandidateProviderContext(
            symbol=symbol,
            observed_at=now,
            complete=True,
            market_session_open=current_session is not None,
            market_session_open_at=(current_session.open_at if current_session else None),
            market_session_close_at=(current_session.close_at if current_session else None),
            event_eligible=event.eligible,
        )


class ProviderShadowPlanContextSource:
    """Resolve exact regular-session and event facts for a Shadow plan cycle."""

    def __init__(
        self,
        *,
        calendar: CandidateCalendarSource,
        profiles: CandidateProfileSource,
        earnings: CandidateEarningsSource,
        post_close_settlement: timedelta = timedelta(minutes=30),
    ) -> None:
        if not timedelta(minutes=16) <= post_close_settlement <= timedelta(hours=1):
            raise ValueError("Shadow post-close settlement window is invalid.")
        self._calendar = calendar
        self._profiles = profiles
        self._earnings = earnings
        self._post_close_settlement = post_close_settlement

    def context_for_plan(
        self, *, plan: ShadowObservationPlan, now: datetime
    ) -> ShadowPlanCycleContext | None:
        _require_aware(now)
        symbol = plan.paper_plan.symbol.strip().upper()
        try:
            sessions = normalize_market_calendar(
                self._calendar.calendar(
                    (now - timedelta(days=30)).date(),
                    (now + _EVENT_CALENDAR_LOOKAHEAD).date(),
                )
            )
            active = next(
                (
                    session
                    for session in sessions
                    if session.open_at <= now < session.close_at
                ),
                None,
            )
            settled = tuple(
                session
                for session in sessions
                if session.close_at < now
                and now <= session.close_at + self._post_close_settlement
            )
            current = active or (settled[-1] if settled else None)
            if current is None:
                return None
            evidence_at = min(now, current.close_at)
            upcoming = tuple(
                session for session in sessions if session.close_at >= evidence_at
            )
            if len(upcoming) < 5:
                return None
            profile_value = self._profiles.ticker_profile(
                symbol, as_of=evidence_at.astimezone(_NEW_YORK).date()
            )
            profile = instrument_event_profile_from_massive(
                profile_value,
                observed_at=evidence_at,
            )
            earnings = None
            if profile_value.ticker_type is not MassiveTickerType.ETF:
                earnings = earnings_calendar_from_alpha_vantage(
                    symbol,
                    self._earnings.earnings_events(
                        symbol,
                        start=upcoming[0].session_date,
                        end=upcoming[4].session_date,
                    ),
                    observed_at=evidence_at,
                )
            event = evaluate_event_eligibility(
                symbol=symbol,
                profile=profile,
                earnings=earnings,
                next_sessions=upcoming,
                now=evidence_at,
            )
            mandatory_exit = mandatory_event_exit_from_providers(
                self._profiles,
                self._earnings,
                symbol,
                sessions,
                evidence_at,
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
        if mandatory_exit is None:
            return None
        event_snapshot_hash = canonical_hash(
            {
                "schema_version": "shadow-event-snapshot-v1",
                "source_at": evidence_at,
                "profile": asdict(profile),
                "earnings": None if earnings is None else asdict(earnings),
                "eligibility": asdict(event),
                "mandatory_event_exit_due": mandatory_exit,
            }
        )
        return ShadowPlanCycleContext(
            market_session=current.session_date,
            regular_window_started_at=current.open_at,
            regular_window_ended_at=current.close_at,
            # Plan lineage and research policy are revalidated by the immutable
            # Shadow repository; portfolio capacity is independently claimed
            # against the frozen cohort ledger in that same transaction.
            data_eligible=True,
            event_eligible=event.eligible,
            research_eligible=True,
            cash_eligible=True,
            exposure_eligible=True,
            event_snapshot_current=True,
            mandatory_event_exit_due=mandatory_exit,
            event_snapshot_source_at=evidence_at,
            event_snapshot_hash=event_snapshot_hash,
        )


class PostgresShadowObservationAdapter:
    """Non-authoritative worker hook with durable, deduplicated failure markers."""

    def __init__(
        self,
        *,
        runner: ShadowObservationRunner | QualifiedAndStudyObserver,
        failure_sink: PostgresExecutionDiagnosticFailureSink,
    ) -> None:
        self._runner = runner
        self._failure_sink = failure_sink

    def observe(self, *, preflight: PaperCyclePreflight, now: datetime) -> None:
        result = self._runner.run(
            now=now,
            worker=ShadowWorkerEvidence(
                account_complete=preflight.account_complete,
                account_eligible=preflight.account_eligible,
                reconciliation_complete=preflight.reconciliation_complete,
                reconciliation_clear=preflight.reconciliation_clear,
                bootstrap_clear=preflight.bootstrap_clear,
                cash_eligible=preflight.cash_eligible,
                exposure_eligible=preflight.exposure_eligible,
                broker_policy_eligible=preflight.broker_policy_eligible,
                kill_switch_engaged=preflight.kill_switch_engaged,
                checkpoint_hash=preflight.checkpoint_hash,
            ),
        )
        if result.status == "FAILED_CLOSED":
            raise ShadowObservationFailedClosed(
                getattr(result, "failure_reasons", ()) or ("SHADOW_FAILED_CLOSED_UNCLASSIFIED",)
            )

    def record_failure(self, *, observed_at: datetime) -> None:
        self._failure_sink.record(
            failure_code="SHADOW_EVIDENCE_FAILED_CLOSED",
            observed_at=observed_at,
        )


class VerifiedPaperCandidateContextSource:
    """Join exact DB and provider facts without supplying optimistic defaults."""

    def __init__(
        self,
        *,
        database: CandidateDatabaseContextSource,
        provider: ProviderPaperCandidateContextSource,
        commitments: PortfolioCommitmentSource,
        policy_evidence: PendingPolicyEvidenceSource | None = None,
    ) -> None:
        self._database = database
        self._provider = provider
        self._commitments = commitments
        # None only where the plan is already ACTIVE (unsent-reservation
        # recovery): it is part of the commitment and is not re-admitted.
        self._policy_evidence = policy_evidence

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
        candidate_evidence: PortfolioPolicyEvidence | None = None
        candidate_sector: str | None = None
        policy_reasons: tuple[str, ...] = ()
        if self._policy_evidence is not None:
            candidate_evidence = self._policy_evidence.entry_policy_evidence(
                decision_hash=plan.decision_hash
            )
            if candidate_evidence is None:
                return None
            try:
                candidate_sector = self._policy_evidence.entry_policy_sector(
                    decision_hash=plan.decision_hash
                )
            except ValueError:
                return None
            # The same account-independent rules the atomic claim enforces.
            policy_reasons = entry_portfolio_policy_reasons(
                plan=plan,
                commitment=commitment,
                candidate_policy_evidence=candidate_evidence,
                candidate_sector=candidate_sector,
            )
        return PaperBootstrapInputs(
            portfolio_id=database.portfolio_id,
            candidate_plan=plan,
            instrument_ids=database.instrument_ids,
            expected_positions=commitment.positions,
            portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
            market_session_open=provider.market_session_open,
            market_session_open_at=provider.market_session_open_at,
            market_session_close_at=provider.market_session_close_at,
            data_eligible=database.data_lineage_fresh,
            event_eligible=provider.event_eligible,
            research_eligible=database.research_eligible,
            exposure_eligible=database.exposure_eligible and not policy_reasons,
            kill_switch_engaged=database.kill_switch_engaged,
            same_symbol_active_plan=database.same_symbol_active_plan,
            portfolio_commitment=(commitment if candidate_evidence is not None else None),
            candidate_policy_evidence=candidate_evidence,
            candidate_policy_sector=candidate_sector,
            portfolio_policy_reasons=policy_reasons,
        )


class PostgresPendingPlanInputSource:
    """Select an actionable hash-verified plan without head-of-line blocking."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        context: PaperCandidateContextSource,
        quote_source: ActivationQuoteSource | None = None,
        idle: PaperBootstrapInputSource | None = None,
        refresh_policy: PaperCheckpointRefreshPolicy | None = None,
        evidence: PlanExecutionEvidenceCollector | None = None,
        starvation_assessor: PostgresExecutionStarvationAssessor | None = None,
        diagnostic_failure_recorder: Callable[..., None] | None = None,
        clock: Callable[[], datetime] | None = None,
        limit: int = 24,
    ) -> None:
        if not 1 <= limit <= 24:
            raise ValueError("Pending-plan limit must be between 1 and 24.")
        self._repository = repository
        self._context = context
        self._quote_source = quote_source
        self._idle = idle
        self._refresh_policy = refresh_policy
        self._evidence = evidence
        self._starvation_assessor = starvation_assessor
        self._diagnostic_failure_recorder = diagnostic_failure_recorder
        self._diagnostic_codes: set[str] = set()
        self._clock = clock or _utc_now
        self._limit = limit
        self._active_cycle_started_at: datetime | None = None

    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None:
        _require_aware(now)
        self._diagnostic_codes.clear()
        self._active_cycle_started_at = now
        if self._evidence is not None:
            try:
                self._evidence.begin_cycle(started_at=now)
            except (SQLAlchemyError, RuntimeError, ValueError) as error:
                self._record_diagnostic_failure(error=error, observed_at=now)
        if self._starvation_assessor is not None:
            try:
                self._starvation_assessor.assess_and_persist(
                    as_of=now,
                )
            except (SQLAlchemyError, RuntimeError, ValueError) as error:
                self._record_diagnostic_failure(error=error, observed_at=now)
        pending = self._repository.list_pending_entry_plans(now=now, limit=self._limit)
        if not pending:
            return None if self._idle is None else self._idle.inputs_for_cycle(now=now)
        first_verified: PaperBootstrapInputs | None = None
        first_gate_eligible: PaperBootstrapInputs | None = None
        context_unavailable = False
        verified: list[tuple[PendingEntryPlan, PaperBootstrapInputs]] = []
        for candidate in pending:
            plan = candidate.paper_trade_plan
            if plan.symbol in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS:
                # Benchmark/sensor symbols are never Champion candidates: retire
                # the unsubmitted plan through the audited permanent-cancel path
                # (PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION), never claim it.
                self._retire_excluded_plan(candidate, now=now)
                continue
            if candidate.instrument_asset_type not in (None, "EQUITY_OR_ETF"):
                # Never executable here (CANDIDATE_ACTIVE_INSTRUMENTS_SQL): the
                # planner recorded CHAMPION_PLAN_NOT_EXECUTABLE at publication.
                # Gate-blocked like a held symbol, not a context failure.
                continue
            inputs = self._context.inputs_for_candidate(plan=plan, now=now)
            if inputs is not None and inputs.candidate_plan == plan:
                if inputs.same_symbol_active_plan:
                    # Held symbol: the plan stays pending but gate-blocked. It
                    # is not an entry candidate and not a context failure. W-19:
                    # the specific code (the planner's name for the same ACTIVE
                    # same-symbol condition) follows the generic one; nothing reads
                    # it to decide anything.
                    self._record_observation(
                        candidate=candidate,
                        inputs=inputs,
                        snapshot=None,
                        received_at=now,
                        outcome="BLOCKED",
                        reason_codes=("PLAN_CONTEXT_GATES_BLOCKED", SAME_SYMBOL_ACTIVE_PLAN),
                    )
                    continue
                first_verified = first_verified or inputs
                if not _entry_refresh_requires_broker(inputs):
                    # Includes plans the atomic claim would reject under the
                    # portfolio policy: skipped here, never triggered.
                    self._record_observation(
                        candidate=candidate,
                        inputs=inputs,
                        snapshot=None,
                        received_at=now,
                        outcome="BLOCKED",
                        reason_codes=(
                            "PLAN_CONTEXT_GATES_BLOCKED",
                            *inputs.portfolio_policy_reasons,
                        ),
                    )
                    continue
                first_gate_eligible = first_gate_eligible or inputs
                verified.append((candidate, inputs))
            else:
                context_unavailable = True
                self._record_observation(
                    candidate=candidate,
                    inputs=None,
                    snapshot=None,
                    received_at=now,
                    outcome="ERROR",
                    reason_codes=("PLAN_CONTEXT_UNAVAILABLE",),
                )
        if first_verified is None and not context_unavailable:
            # Every pending plan is for a symbol that already has an ACTIVE
            # plan: no entry candidate exists, exactly as with no pending plan.
            return None if self._idle is None else self._idle.inputs_for_cycle(now=now)
        actionable: PaperBootstrapInputs | None = None
        if (
            verified
            and self._quote_source is not None
            and isinstance(self._quote_source, BatchActivationQuoteSource)
        ):
            received_at = self._clock()
            batch_failed = False
            try:
                # Several pending plans may share a symbol; the provider batch
                # requires unique symbols, and each snapshot serves every plan.
                symbols = tuple(
                    dict.fromkeys(
                        candidate.paper_trade_plan.symbol for candidate, _ in verified
                    )
                )
                snapshots = self._quote_source.activation_snapshots(symbols)
                received_at = self._clock()
                receive_delay = received_at - now
                if (
                    set(snapshots) != set(symbols)
                    or any(snapshots[symbol].symbol != symbol for symbol in symbols)
                    or received_at.tzinfo is None
                    or received_at.utcoffset() is None
                    or not (timedelta(0) <= receive_delay <= _PENDING_QUOTE_RECEIVE_MAX_DELAY)
                ):
                    raise ValueError("Batch activation receive time is invalid.")
            except (AlpacaMarketDataError, ValueError):
                snapshots = {}
                batch_failed = True
            if batch_failed:
                # The aggregate evidence remains explicitly incomplete, while
                # bounded single-symbol hints keep one bad snapshot from
                # head-of-line blocking a different actionable plan.
                for candidate, inputs in verified:
                    self._record_observation(
                        candidate=candidate,
                        inputs=inputs,
                        snapshot=None,
                        received_at=received_at,
                        outcome="ERROR",
                        reason_codes=("BATCH_ACTIVATION_QUOTE_UNAVAILABLE",),
                    )
                for candidate, inputs in verified:
                    if _pending_plan_is_actionable(
                        plan=candidate.paper_trade_plan,
                        inputs=inputs,
                        quote_source=self._quote_source,
                        clock=self._clock,
                        now=now,
                    ):
                        actionable = inputs
                        break
            else:
                for candidate, inputs in verified:
                    snapshot = snapshots[candidate.paper_trade_plan.symbol]
                    review = _pending_plan_review(
                        plan=candidate.paper_trade_plan,
                        inputs=inputs,
                        snapshot=snapshot,
                        received_at=received_at,
                    )
                    self._record_observation(
                        candidate=candidate,
                        inputs=inputs,
                        snapshot=snapshot,
                        received_at=received_at,
                        outcome=_execution_evidence_outcome(review.outcome),
                        reason_codes=review.reasons,
                    )
                    if actionable is None and review.outcome in {
                        EligibilityOutcome.ELIGIBLE,
                        EligibilityOutcome.CANCEL_PERMANENTLY,
                    }:
                        actionable = inputs
        else:
            for candidate, inputs in verified:
                if self._quote_source is None or _pending_plan_is_actionable(
                    plan=candidate.paper_trade_plan,
                    inputs=inputs,
                    quote_source=self._quote_source,
                    clock=self._clock,
                    now=now,
                ):
                    actionable = actionable or inputs
                    break
        if actionable is not None:
            return actionable
        selected = first_gate_eligible or first_verified
        if selected is not None:
            if (
                not _entry_refresh_requires_broker(selected)
                and self._refresh_policy is not None
                and not self._refresh_policy.refresh_due(now=now)
            ):
                return replace(selected, checkpoint_refresh_due=False)
            return selected
        # A blocked candidate must not starve broker observation or existing
        # entry protection recovery.  This fallback cannot authorize a new entry.
        if self._idle is not None:
            observation_inputs = self._idle.inputs_for_cycle(now=now)
            if observation_inputs is not None:
                return replace(
                    observation_inputs,
                    candidate_plan=None,
                    market_session_open=False,
                    data_eligible=False,
                    event_eligible=False,
                    research_eligible=False,
                    exposure_eligible=False,
                    entry_context_unavailable=True,
                )
        raise PaperRuntimeUnavailable(
            "Pending Paper plans exist but none has a verified execution context."
        )

    def _record_diagnostic_failure(self, *, error: Exception, observed_at: datetime) -> None:
        failure_code = f"EXECUTION_EVIDENCE_{type(error).__name__.upper()}"
        self._diagnostic_codes.add(failure_code)
        if self._diagnostic_failure_recorder is None:
            return
        with suppress(SQLAlchemyError, RuntimeError, ValueError):
            self._diagnostic_failure_recorder(
                failure_code=failure_code,
                observed_at=observed_at,
            )

    def diagnostic_reason_codes(self) -> tuple[str, ...]:
        return tuple(sorted(self._diagnostic_codes))

    def _retire_excluded_plan(self, candidate: PendingEntryPlan, *, now: datetime) -> None:
        plan = candidate.paper_trade_plan
        evidence: dict[str, object] = {
            "plan_decision_hash": plan.decision_hash,
            "source": "CHAMPION_CANDIDATE_EXCLUSION",
            "policy_version": CHAMPION_CANDIDATE_EXCLUSION_POLICY,
            "symbol": plan.symbol,
            "instrument_asset_type": candidate.instrument_asset_type,
            "excluded_symbols": sorted(CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS),
            "observed_at": now.astimezone(UTC).isoformat(),
        }
        # Idempotent: an already CANCELED plan returns False and appends nothing.
        self._repository.cancel_pending_entry_plan(
            decision_hash=plan.decision_hash,
            reason_codes=(CHAMPION_EXCLUDED_SYMBOL_REASON,),
            activation_evidence=evidence,
            activation_evidence_hash=canonical_hash(evidence),
            canceled_at=now,
        )

    def _record_observation(
        self,
        *,
        candidate: PendingEntryPlan,
        inputs: PaperBootstrapInputs | None,
        snapshot: AlpacaActivationSnapshot | None,
        received_at: datetime,
        outcome: str,
        reason_codes: tuple[str, ...],
    ) -> None:
        if (
            self._evidence is None
            or inputs is None
            or inputs.market_session_open is not True
            or inputs.market_session_open_at is None
            or inputs.market_session_close_at is None
        ):
            return
        plan = candidate.paper_trade_plan
        expected_start, expected_end = _execution_evidence_window(
            plan=plan,
            inputs=inputs,
            received_at=received_at,
        )
        self._evidence.observe(
            PlanActivationObservation(
                trade_plan_id=candidate.trade_plan_id,
                plan_decision_hash=plan.decision_hash,
                strategy_id=plan.strategy_id,
                strategy_version=plan.strategy_version,
                symbol=plan.symbol,
                market_session=received_at.astimezone(_NEW_YORK).date(),
                expected_window_started_at=expected_start,
                expected_window_ended_at=expected_end,
                cycle_started_at=self._evidence_cycle_started_at(received_at),
                cycle_received_at=received_at,
                provider_quote_at=(snapshot.quote_at if snapshot is not None else None),
                provider_trade_at=(snapshot.trade_at if snapshot is not None else None),
                feed=snapshot.feed if snapshot is not None else None,
                bid=snapshot.bid if snapshot is not None else None,
                ask=snapshot.ask if snapshot is not None else None,
                last_trade=snapshot.last_trade if snapshot is not None else None,
                outcome=outcome,
                reason_codes=reason_codes,
                market_session_open=(inputs.market_session_open is True if inputs else False),
                data_eligible=(inputs.data_eligible is True if inputs else False),
                event_eligible=(inputs.event_eligible is True if inputs else False),
                research_eligible=(inputs.research_eligible is True if inputs else False),
                exposure_eligible=(inputs.exposure_eligible is True if inputs else False),
                kill_switch_disengaged=(not inputs.kill_switch_engaged if inputs else False),
            )
        )

    def _evidence_cycle_started_at(self, received_at: datetime) -> datetime:
        del received_at
        # The collector validates this against the active cycle; the pending
        # source owns that cycle and retains the exact caller timestamp here.
        if self._active_cycle_started_at is None:
            raise ValueError("Execution evidence cycle has not started.")
        return self._active_cycle_started_at


def _session_open_at_receipt(inputs: PaperBootstrapInputs, received_at: datetime) -> bool:
    return inputs.market_session_open is True and (
        inputs.market_session_close_at is None or received_at < inputs.market_session_close_at
    )


def _pending_plan_review(
    *,
    plan: PaperTradePlan,
    inputs: PaperBootstrapInputs,
    snapshot: AlpacaActivationSnapshot,
    received_at: datetime,
) -> Any:
    observation = activation_observation_from_alpaca(
        snapshot,
        observed_at=received_at,
        regular_session_open=_session_open_at_receipt(inputs, received_at),
    )
    return check_plan_eligibility(
        plan=plan,
        execution=new_paper_execution(plan),
        gates=PaperExecutionGates(
            provider_connectivity_enabled=True,
            paper_order_submission_enabled=True,
            live_execution_enabled=False,
            data_eligible=inputs.data_eligible is True,
            event_eligible=inputs.event_eligible is True,
            research_eligible=inputs.research_eligible is True,
            cash_eligible=True,
            exposure_eligible=inputs.exposure_eligible is True,
            broker_policy_eligible=True,
            reconciliation_clean=True,
            kill_switch_engaged=inputs.kill_switch_engaged,
        ),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        observation=observation,
        now=received_at,
    )


def _execution_evidence_window(
    *,
    plan: PaperTradePlan,
    inputs: PaperBootstrapInputs,
    received_at: datetime,
) -> tuple[datetime, datetime]:
    assert inputs.market_session_open_at is not None
    assert inputs.market_session_close_at is not None
    return entry_session_window(
        valid_from=plan.valid_from, expires_at=plan.expires_at,
        session_date=inputs.market_session_open_at.astimezone(_NEW_YORK).date(),
        open_at=inputs.market_session_open_at, close_at=inputs.market_session_close_at,
    )


def _execution_evidence_outcome(outcome: EligibilityOutcome) -> str:
    if outcome is EligibilityOutcome.ELIGIBLE:
        return "ELIGIBLE"
    if outcome is EligibilityOutcome.CANCEL_PERMANENTLY:
        return "CANCEL"
    if outcome is EligibilityOutcome.WAIT:
        return "WAIT"
    return "BLOCKED"


def _pending_plan_is_actionable(
    *,
    plan: PaperTradePlan,
    inputs: PaperBootstrapInputs,
    quote_source: ActivationQuoteSource,
    clock: Callable[[], datetime],
    now: datetime,
) -> bool:
    """Use a read-only quote hint to prioritize eligible or terminal plans.

    The real preflight and atomic claim repeat every check with fresh evidence;
    this helper grants no authority and only prevents a waiting plan from
    starving a later plan in the same polling cycle.
    """
    try:
        snapshot = quote_source.activation_snapshot(plan.symbol)
        received_at = clock()
        if received_at.tzinfo is None or received_at.utcoffset() is None:
            return False
        receive_delay = received_at - now
        if not timedelta(0) <= receive_delay <= _PENDING_QUOTE_RECEIVE_MAX_DELAY:
            return False
        observation = activation_observation_from_alpaca(
            snapshot,
            observed_at=received_at,
            regular_session_open=_session_open_at_receipt(inputs, received_at),
        )
        review = check_plan_eligibility(
            plan=plan,
            execution=new_paper_execution(plan),
            gates=PaperExecutionGates(
                provider_connectivity_enabled=True,
                paper_order_submission_enabled=True,
                live_execution_enabled=False,
                data_eligible=inputs.data_eligible is True,
                event_eligible=inputs.event_eligible is True,
                research_eligible=inputs.research_eligible is True,
                cash_eligible=True,
                exposure_eligible=inputs.exposure_eligible is True,
                broker_policy_eligible=True,
                reconciliation_clean=True,
                kill_switch_engaged=inputs.kill_switch_engaged,
            ),
            approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
            observation=observation,
            now=received_at,
        )
    except (AlpacaMarketDataError, ValueError):
        return False
    return review.outcome in {
        EligibilityOutcome.ELIGIBLE,
        EligibilityOutcome.CANCEL_PERMANENTLY,
    }


class PostgresPaperReconciliationInputSource:
    """Load only durable portfolio facts needed for an idle broker checkpoint."""

    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        commitments: PortfolioCommitmentSource,
    ) -> None:
        self._factory = factory
        self._commitments = commitments

    def inputs_for_cycle(self, *, now: datetime) -> PaperBootstrapInputs | None:
        _require_aware(now)
        refresh_due = self.refresh_due(now=now)
        try:
            with self._factory.begin() as session:
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                portfolios = tuple(
                    session.execute(text(PAPER_RECONCILIATION_PORTFOLIO_SQL)).mappings().all()
                )
                instruments = tuple(
                    session.execute(text(CANDIDATE_ACTIVE_INSTRUMENTS_SQL)).mappings().all()
                )
        except Exception:
            return None
        if len(portfolios) != 1:
            return None
        portfolio = portfolios[0]
        try:
            portfolio_valid = (
                portfolio["portfolio_key"] == _CHAMPION_PORTFOLIO
                and portfolio["environment"] == "PAPER"
                and portfolio["broker"] == "ALPACA_PAPER"
                and portfolio["execution_mode"] == "JOURNAL_FIRST"
                and portfolio["policy_version"] == _CHAMPION_POLICY_VERSION
            )
        except (KeyError, TypeError):
            return None
        if not portfolio_valid:
            return None
        try:
            portfolio_id = _uuid(portfolio["id"])
            instrument_ids = _reconciliation_instrument_mapping(instruments)
            if instrument_ids is None:
                return None
            commitment = self._commitments.portfolio_commitment(portfolio_id=portfolio_id)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return None
        if (
            commitment.portfolio_id != portfolio_id
            or any(
                instrument_id not in frozenset(instrument_ids.values())
                for instrument_id in commitment.positions
            )
        ):
            return None
        return PaperBootstrapInputs(
            portfolio_id=portfolio_id,
            instrument_ids=instrument_ids,
            expected_positions=commitment.positions,
            portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
            kill_switch_engaged=False,
            checkpoint_refresh_due=refresh_due,
            portfolio_commitment_complete=commitment.complete,
        )

    def refresh_due(self, *, now: datetime) -> bool:
        """Keep broker observations within the UI's 120-second freshness budget."""
        _require_aware(now)
        try:
            with self._factory.begin() as session:
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                rows = tuple(
                    session.execute(text(LATEST_PAPER_RECONCILIATION_CHECKPOINT_SQL))
                    .mappings()
                    .all()
                )
        except Exception:
            return True
        if len(rows) != 1:
            return True
        checkpoint = rows[0]
        observed_at = checkpoint.get("broker_observed_at")
        return not (
            checkpoint.get("status") == "CLEAR"
            and checkpoint.get("broker") == "ALPACA_PAPER"
            and checkpoint.get("position_snapshot_complete") is True
            and checkpoint.get("position_snapshot_broker") == "ALPACA_PAPER"
            and checkpoint.get("position_snapshot_observed_at") == observed_at
            and isinstance(observed_at, datetime)
            and observed_at <= now
            and now < observed_at + _IDLE_RECONCILIATION_MIN_INTERVAL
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
                # Follow-up stops and cancels own their own intent under the same
                # Trade Plan (the hydration query is plan-scoped); only the entry
                # dispatch must be the ENTRY intent itself.
                if (
                    dispatch.purpose == "ENTRY"
                    and dispatch.order_intent_id != item.order_intent_id
                ):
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
                        prepared_at=dispatch.prepared_at,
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

    def current_exit_work(
        self, *, decision_hash: str, now: datetime,
    ) -> PaperExitRecoveryWork | None:
        """Recheck just this holding, retaining strict hydration and terminal changes."""
        _require_aware(now)
        recovered = self._repository.get_exit(decision_hash)
        return _paper_exit_recovery_work(recovered) if recovered is not None else None


class PostgresPaperPreflightAdapter:
    """Read broker bootstrap truth and persist one correlated checkpoint."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        bootstrap: PaperBootstrapWorkflow,
        inputs: PaperBootstrapInputSource,
        evidence: PlanExecutionEvidenceCollector | None = None,
        freshness_seconds: int = 60,
        recovery_context: PaperCandidateContextSource | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not 1 <= freshness_seconds <= 300:
            raise ValueError("Freshness must be between 1 and 300 seconds.")
        self._repository = repository
        self._bootstrap = bootstrap
        self._inputs = inputs
        self._evidence = evidence
        self._freshness_seconds = freshness_seconds
        self._recovery_context = recovery_context
        self._clock = clock

    def run_preflight(self, *, now: datetime) -> PaperCyclePreflight:
        _require_aware(now)
        inputs = self._inputs.inputs_for_cycle(now=now)
        if inputs is None:
            return PaperCyclePreflight(
                kill_switch_engaged=False,
                reason_codes=("NO_PENDING_PLAN",),
            )
        return self._preflight_from_inputs(inputs, now=now)

    def run_recovery_preflight(
        self, *, plan: PaperTradePlan, now: datetime,
    ) -> PaperCyclePreflight:
        _require_aware(now)
        if self._recovery_context is None:
            return PaperCyclePreflight(reason_codes=("ENTRY_RECOVERY_CONTEXT_UNAVAILABLE",))
        # Recovery performs a separate broker collection after ordinary preflight.
        # Its real start time must not alias that earlier checkpoint's account
        # and position observations, which have one-to-one checkpoint ownership.
        collected_at = self._clock()
        _require_aware(collected_at)
        if collected_at <= now:
            return PaperCyclePreflight(reason_codes=("ENTRY_RECOVERY_CLOCK_INVALID",))
        now = collected_at
        inputs = self._recovery_context.inputs_for_candidate(plan=plan, now=now)
        # PS-107: name the sub-cause beside the generic code (reporting only).
        detail = (
            "ENTRY_RECOVERY_INPUTS_MISSING" if inputs is None
            else "ENTRY_RECOVERY_CANDIDATE_MISMATCH" if inputs.candidate_plan != plan
            else "ENTRY_RECOVERY_INPUTS_INCOMPLETE" if not inputs.complete
            else None
        )
        if detail is not None:
            return PaperCyclePreflight(
                reason_codes=("ENTRY_RECOVERY_CONTEXT_UNAVAILABLE", detail),
            )
        assert inputs is not None
        return self._preflight_from_inputs(inputs, now=now, record_cycle_evidence=False)

    def _preflight_from_inputs(
        self, inputs: PaperBootstrapInputs, *, now: datetime, record_cycle_evidence: bool = True,
    ) -> PaperCyclePreflight:
        if not inputs.checkpoint_complete:
            return PaperCyclePreflight(reason_codes=("PREFLIGHT_INPUT_INCOMPLETE",))

        plan = inputs.candidate_plan
        instrument_ids = inputs.instrument_ids
        expected_positions = inputs.expected_positions
        assert instrument_ids is not None
        assert expected_positions is not None

        # Broker truth is useful outside an entry window.  Keep every entry gate
        # fail-closed, but still take the same account/position/order reads and
        # persist their correlated checkpoint for owner recommendation freshness.
        market_session_open = inputs.market_session_open is True
        data_eligible = inputs.data_eligible is True
        event_eligible = inputs.event_eligible is True
        research_eligible = inputs.research_eligible is True
        exposure_eligible = inputs.exposure_eligible is True
        reasons: list[str] = []
        if inputs.entry_context_unavailable:
            reasons.append("PLAN_CONTEXT_UNAVAILABLE")
        elif plan is None:
            reasons.append("NO_PENDING_PLAN")
        elif not market_session_open:
            reasons.append("MARKET_SESSION_CLOSED")
        if inputs.kill_switch_engaged:
            reasons.append("KILL_SWITCH_ENGAGED")
        if not inputs.portfolio_commitment_complete:
            reasons.append("PORTFOLIO_COMMITMENT_INCOMPLETE")
        if not inputs.checkpoint_refresh_due:
            # Throttled only for a gate-blocked candidate while the latest
            # checkpoint is CLEAR and younger than the idle interval. This path
            # reads no broker facts, so name the candidate gate; otherwise the
            # worker would infer reconciliation/account failure from the unset
            # fields. The preflight stays unsafe for entry either way.
            if plan is not None and market_session_open:
                for eligible, code in (
                    (data_eligible, "DATA_INELIGIBLE"),
                    (event_eligible, "EVENT_INELIGIBLE"),
                    (research_eligible, "RESEARCH_INELIGIBLE"),
                    (exposure_eligible, "EXPOSURE_INELIGIBLE"),
                ):
                    if not eligible:
                        reasons.append(code)
            return PaperCyclePreflight(
                candidate_plan=plan,
                market_session_open=market_session_open,
                market_session_close_at=inputs.market_session_close_at,
                data_eligible=data_eligible,
                event_eligible=event_eligible,
                research_eligible=research_eligible,
                exposure_eligible=exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
                reason_codes=tuple(reasons),
            )

        known_after = now - _RECENT_ORDER_LOOKBACK
        known_orders = self._repository.list_known_terminal_recent_orders(
            portfolio_id=inputs.portfolio_id,
            observed_after=known_after,
            observed_through=now,
            limit=500,
        )
        if not known_orders.complete:
            reasons.append("KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE")
        known_open_orders = self._repository.list_known_open_orders(
            portfolio_id=inputs.portfolio_id,
            observed_through=now,
            limit=500,
        )
        if not known_open_orders.complete:
            reasons.append("KNOWN_OPEN_ORDERS_INCOMPLETE")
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
                market_session_open=market_session_open,
                market_session_close_at=inputs.market_session_close_at,
                data_eligible=data_eligible,
                event_eligible=event_eligible,
                research_eligible=research_eligible,
                exposure_eligible=exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
                reason_codes=tuple(reasons),
            )

        positions = _position_lines(report.snapshot.positions, instrument_ids)
        if positions is None:
            return PaperCyclePreflight(
                account=account,
                candidate_plan=plan,
                account_complete=report.snapshot.account_read_complete,
                account_eligible=report.account_policy_eligible,
                market_session_open=market_session_open,
                market_session_close_at=inputs.market_session_close_at,
                broker_observed_at=report.snapshot.observed_at,
                data_eligible=data_eligible,
                event_eligible=event_eligible,
                research_eligible=research_eligible,
                exposure_eligible=exposure_eligible,
                kill_switch_engaged=inputs.kill_switch_engaged,
                reason_codes=tuple(reasons),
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
                required_notional=(plan.maximum_notional if plan is not None else Decimal("0")),
                broker_observed_at=report.snapshot.observed_at,
                recorded_at=now,
                idempotency_key=(
                    ("paper-pre-entry:" if plan is not None else "paper-read-only-reconciliation:")
                    + canonical_hash(
                        {
                            "purpose": (
                                "PRE_ENTRY" if plan is not None else "READ_ONLY_RECONCILIATION"
                            ),
                            "decision_hash": (plan.decision_hash if plan is not None else None),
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
            inputs.portfolio_commitment_complete
            and known_orders.complete
            and known_open_orders.complete
            and report.status is PaperBootstrapStatus.CLEAR
            and report.clean
            and checkpoint.status == "CLEAR"
            and checkpoint.known_terminal_recent_orders_snapshot_hash == known_orders.snapshot_hash
            and checkpoint.recent_order_semantic_snapshot_hash == recent_semantic_hash
            and checkpoint.known_open_orders_snapshot_hash == known_open_orders.snapshot_hash
            and checkpoint.portfolio_commitment_snapshot_hash
            == inputs.portfolio_commitment_snapshot_hash
        )
        # PS-100 (reporting only): the same conditions as ``checkpoint_clear``,
        # except that account-policy/cash codes alone are not a broker/journal
        # mismatch. Never feeds a gate.
        checkpoint_mismatch = not checkpoint_clear and not (
            inputs.portfolio_commitment_complete
            and known_orders.complete
            and known_open_orders.complete
            and report.complete
            and set(report.discrepancy_codes) <= _BOOTSTRAP_ACCOUNT_POLICY_CODES
            and set(checkpoint.discrepancy_codes) <= _CHECKPOINT_ACCOUNT_POLICY_CODES
            and checkpoint.known_terminal_recent_orders_snapshot_hash == known_orders.snapshot_hash
            and checkpoint.recent_order_semantic_snapshot_hash == recent_semantic_hash
            and checkpoint.known_open_orders_snapshot_hash == known_open_orders.snapshot_hash
            and checkpoint.portfolio_commitment_snapshot_hash
            == inputs.portfolio_commitment_snapshot_hash
        )
        cash_eligible = plan is not None and (
            account.cash >= plan.maximum_notional
            and account.non_marginable_buying_power >= plan.maximum_notional
        )
        if (
            plan is not None
            and inputs.portfolio_commitment is not None
            and inputs.candidate_policy_evidence is not None
            and entry_portfolio_claim_reasons(
                plan=plan,
                commitment=inputs.portfolio_commitment,
                candidate_policy_evidence=inputs.candidate_policy_evidence,
                candidate_sector=inputs.candidate_policy_sector,
                # Exactly the account facts this checkpoint records and the
                # atomic claim reads back (checkpoint equity/cash/buying power).
                equity=account.equity,
                cash=account.cash,
                buying_power=account.non_marginable_buying_power,
            )
        ):
            exposure_eligible = False
        if record_cycle_evidence and self._evidence is not None:
            self._evidence.mark_cycle_health(
                CycleExecutionHealth(
                    broker_healthy=(
                        report.snapshot.account_read_complete
                        and report.snapshot.positions_read_complete
                        and report.snapshot.open_orders_read_complete
                        and report.snapshot.open_orders_page_complete
                        and report.snapshot.recent_orders_read_complete
                        and report.snapshot.recent_orders_page_complete
                    ),
                    reconciliation_healthy=checkpoint_clear,
                    checkpoint_hash=checkpoint.checkpoint_hash,
                )
            )
        return PaperCyclePreflight(
            account=account,
            candidate_plan=plan,
            account_complete=report.snapshot.account_read_complete,
            account_eligible=report.account_policy_eligible,
            market_session_open=market_session_open,
            market_session_close_at=inputs.market_session_close_at,
            reconciliation_complete=True,
            reconciliation_clear=checkpoint_clear,
            bootstrap_clear=checkpoint_clear,
            checkpoint_mismatch=checkpoint_mismatch,
            broker_observed_at=report.snapshot.observed_at,
            checkpoint_id=checkpoint.checkpoint_id,
            checkpoint_hash=checkpoint.checkpoint_hash,
            known_terminal_recent_orders_snapshot_hash=known_orders.snapshot_hash,
            recent_order_semantic_snapshot_hash=recent_semantic_hash,
            known_open_orders_snapshot_hash=known_open_orders.snapshot_hash,
            portfolio_commitment_snapshot_hash=(inputs.portfolio_commitment_snapshot_hash),
            data_eligible=data_eligible,
            event_eligible=event_eligible,
            research_eligible=research_eligible,
            cash_eligible=cash_eligible,
            exposure_eligible=exposure_eligible,
            broker_policy_eligible=report.account_policy_eligible,
            kill_switch_engaged=inputs.kill_switch_engaged,
            reason_codes=tuple(reasons),
        )


class PostgresTriggeredClaimAdapter:
    """Evaluate one exact activation observation before the exact durable claim."""

    def __init__(
        self,
        *,
        repository: PaperWorkerRepository,
        quote_source: ActivationQuoteSource,
        evidence: PlanExecutionEvidenceCollector | None = None,
        reconciliation_max_age_seconds: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 1 <= reconciliation_max_age_seconds <= 300:
            raise ValueError("Reconciliation age must be between 1 and 300 seconds.")
        self._repository = repository
        self._quote_source = quote_source
        self._evidence = evidence
        self._reconciliation_max_age_seconds = reconciliation_max_age_seconds
        self._clock = clock or _utc_now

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
    ) -> PaperExecutionWork | None:
        _require_aware(now)
        if not submission_enabled or paper_account_policy_reason_codes(
            account,
            required_notional=candidate_plan.maximum_notional,
        ):
            return None
        snapshot = self._quote_source.activation_snapshot(candidate_plan.symbol)
        received_at = self._clock()
        if received_at.tzinfo is None or received_at.utcoffset() is None:
            return None
        receive_age = received_at - now
        if (
            not timedelta(0)
            <= receive_age
            <= timedelta(seconds=self._reconciliation_max_age_seconds)
        ):
            return None
        if regular_session_close_at is not None:
            _require_aware(regular_session_close_at)
            regular_session_open = regular_session_open and received_at < regular_session_close_at
        observation = activation_observation_from_alpaca(
            snapshot,
            observed_at=received_at,
            regular_session_open=regular_session_open,
        )
        execution = new_paper_execution(candidate_plan)
        eligibility = check_plan_eligibility(
            plan=candidate_plan,
            execution=execution,
            gates=gates,
            approval=approval,
            observation=observation,
            now=received_at,
        )
        if (
            eligibility.reasons == ("STALE_OR_FUTURE_OBSERVATION",)
            and not stale_data.quote_is_fresh(
                bid=snapshot.bid, ask=snapshot.ask, quote_at=snapshot.quote_at, now=received_at,
            )
        ):
            # Skip this cycle and retry next poll; counted for the 2-week review.
            stale_data.record_skip("ENTRY", candidate_plan.symbol, "QUOTE_STALE", received_at)
        else:
            stale_data.record_fresh("ENTRY", candidate_plan.symbol, received_at)
        if self._evidence is not None:
            self._evidence.replace_with_authoritative(
                plan_decision_hash=candidate_plan.decision_hash,
                cycle_received_at=received_at,
                provider_quote_at=snapshot.quote_at,
                provider_trade_at=snapshot.trade_at,
                feed=snapshot.feed,
                bid=snapshot.bid,
                ask=snapshot.ask,
                last_trade=snapshot.last_trade,
                outcome=_execution_evidence_outcome(eligibility.outcome),
                reason_codes=eligibility.reasons,
            )
            self._evidence.mark_cycle_health(CycleExecutionHealth(worker_healthy=True))
        evidence = _activation_evidence(candidate_plan, snapshot, received_at)
        evidence_hash = canonical_hash(evidence)
        if eligibility.outcome is EligibilityOutcome.CANCEL_PERMANENTLY:
            self._repository.cancel_pending_entry_plan(
                decision_hash=candidate_plan.decision_hash,
                reason_codes=eligibility.reasons,
                activation_evidence=evidence,
                activation_evidence_hash=evidence_hash,
                canceled_at=received_at,
            )
            return None
        if eligibility.outcome is not EligibilityOutcome.ELIGIBLE:
            return None
        try:
            claimed = self._repository.claim_triggered_entry_intent(
                decision_hash=candidate_plan.decision_hash,
                checkpoint_id=checkpoint_id,
                known_terminal_recent_orders_snapshot_hash=(
                    known_terminal_recent_orders_snapshot_hash
                ),
                recent_order_semantic_snapshot_hash=recent_order_semantic_snapshot_hash,
                known_open_orders_snapshot_hash=known_open_orders_snapshot_hash,
                portfolio_commitment_snapshot_hash=portfolio_commitment_snapshot_hash,
                activation_evidence_hash=evidence_hash,
                initial_execution=execution,
                activated_at=received_at,
                submission_enabled=submission_enabled,
                reconciliation_max_age_seconds=self._reconciliation_max_age_seconds,
            )
        except PortfolioPolicyClaimBlocked as blocked:
            # Only the portfolio-policy rule outcome is a gate block; every
            # other PersistenceConflict propagates and fails the cycle closed.
            reason_codes = ("PLAN_CONTEXT_GATES_BLOCKED", *blocked.reason_codes)
            if self._evidence is not None:
                with suppress(ValueError):
                    self._evidence.replace_with_authoritative(
                        plan_decision_hash=candidate_plan.decision_hash,
                        cycle_received_at=received_at,
                        provider_quote_at=snapshot.quote_at,
                        provider_trade_at=snapshot.trade_at,
                        feed=snapshot.feed,
                        bid=snapshot.bid,
                        ask=snapshot.ask,
                        last_trade=snapshot.last_trade,
                        outcome="BLOCKED",
                        reason_codes=reason_codes,
                    )
            raise EntryClaimGateBlocked(reason_codes) from blocked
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
        execution_evidence: PlanExecutionEvidenceCollector | None = None,
        execution_starvation_assessor: PostgresExecutionStarvationAssessor | None = None,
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
        self._execution_evidence = execution_evidence
        self._execution_starvation_assessor = execution_starvation_assessor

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
            shadow_repository = PostgresShadowChallengerRepository(factory)
            diagnostic_failures = PostgresExecutionDiagnosticFailureSink(factory)
            if self._execution_starvation_assessor is None:
                self._execution_starvation_assessor = PostgresExecutionStarvationAssessor(factory)
            execution_starvation_assessor = self._execution_starvation_assessor
            if self._execution_evidence is None:
                self._execution_evidence = PlanExecutionEvidenceCollector(
                    PostgresPlanExecutionBucketSink(factory)
                )
            execution_evidence = self._execution_evidence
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
                policy_evidence=repository,
            )
            reconciliation_inputs = PostgresPaperReconciliationInputSource(
                factory=factory,
                commitments=repository,
            )
            pending = PostgresPendingPlanInputSource(
                repository=repository,
                context=context,
                quote_source=market_data,
                idle=reconciliation_inputs,
                refresh_policy=reconciliation_inputs,
                evidence=execution_evidence,
                starvation_assessor=execution_starvation_assessor,
                diagnostic_failure_recorder=diagnostic_failures.record,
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
                    action_specific_evidence_enabled=settings.action_specific_exit_evidence_enabled,
                    poll_seconds=settings.worker_poll_seconds,
                )
            else:
                exit_observations = self._exit_observation_builder(
                    factory,
                    alpaca,
                    market_data,
                    massive,
                    alpha_vantage,
                )
            preflight = PostgresPaperPreflightAdapter(
                repository=repository,
                bootstrap=PaperBootstrapWorkflow(alpaca),
                inputs=pending,
                evidence=execution_evidence,
                recovery_context=VerifiedPaperCandidateContextSource(
                    database=PostgresCandidateDatabaseContextSource(
                        factory, recovering_entry=True,
                    ),
                    provider=provider_context, commitments=repository,
                ),
            )
            shadow_contexts = ProviderShadowPlanContextSource(
                calendar=alpaca, profiles=massive, earnings=alpha_vantage)
            shadow_intervals = ProviderShadowIntervalSource(alpaca=market_data, massive=massive)
            shadow_runner: ShadowObservationRunner | QualifiedAndStudyObserver
            if settings.cancellation_study_enabled:
                shadow_runner = QualifiedAndStudyObserver(
                    qualified=shadow_repository,
                    study=PostgresCancellationStudyRepository(factory), contexts=shadow_contexts,
                    quotes=market_data, intervals=shadow_intervals)
            else:
                shadow_runner = ShadowObservationRunner(
                    repository=shadow_repository, contexts=shadow_contexts,
                    quotes=market_data, intervals=shadow_intervals)
            from swing_trading_assistant.capability_reporting_repository import (
                PostgresProtectionReportingVerifier,
            )

            runtime = PaperWorkerRuntime(
                preflight=preflight,
                entry_recovery_preflight=preflight,
                recovery=PostgresPaperRecoveryAdapter(repository),
                claims=PostgresTriggeredClaimAdapter(
                    repository=repository,
                    quote_source=market_data,
                    evidence=execution_evidence,
                ),
                execution_workflow=PaperExecutionWorkflow(
                    journal=entry_journal,
                    quote_source=market_data,
                    broker=alpaca,
                    # PS-091: observe a working entry briefly after its ACK so a
                    # quick fill gets its GTC stop in the same cycle.
                    entry_fill_observation_reads=ENTRY_FILL_OBSERVATION_READS,
                ),
                exit_recovery=PostgresPaperExitRecoveryAdapter(exit_journal),
                exit_observations=exit_observations,
                exit_application_workflow=PaperExitApplicationWorkflow(
                    journal=exit_journal,
                    broker=alpaca,
                    action_refresher=(exit_observations if isinstance(
                        exit_observations, PostgresPaperExitObservationSource,
                    ) else None),
                    # PS-087: the Alpaca Paper client replaces a runner stop
                    # atomically (PATCH) instead of cancel-then-submit.
                    stop_replace_enabled=isinstance(alpaca, PaperExitReplaceBroker),
                ),
                exit_initializer=exit_journal,
                shadow_observer=PostgresShadowObservationAdapter(
                    runner=shadow_runner,
                    failure_sink=diagnostic_failures,
                ),
                safety=POSTGRES_SUPERVISOR_SAFETY,
                diagnostic_reason_codes=pending.diagnostic_reason_codes,
                protection_reporting_verifier=PostgresProtectionReportingVerifier(factory),
                # PS-102: read-only client-ID lookup; closes only on HTTP 404.
                rejected_stop_resolver=RejectedProtectiveStopResolver(
                    journal=entry_journal, broker=alpaca,
                ),
                close_callback=lambda: _close_paper_resources(
                    factory, alpaca, market_data, massive, alpha_vantage
                ),
            )
        except Exception:
            _close_paper_resources(factory, alpaca, market_data, massive, alpha_vantage)
            raise
        return runtime

    def close(self) -> None:
        """Discard process-local partial buckets without poisoning a restart."""
        if self._execution_evidence is not None:
            self._execution_evidence.abandon_open_buckets()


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
    reserved_entry: bool = False,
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
            reserved_entry=reserved_entry,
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
        lifecycle_exposure = _lifecycle_allows_candidate(
            lifecycle, plan_snapshot, reserved_entry=reserved_entry,
        )
        breaker_complete, kill_switch_engaged = _verified_breaker_state(breakers, evaluated_at)
        if not breaker_complete:
            return None

        research_gate = evaluation_snapshot["research_gate"]
        research_complete = research_gate == "NOT_REQUIRED_RESEARCH_DISABLED"
        research_eligible = research_complete and plan["research_packet_id"] is None
        exposure_eligible = lifecycle_exposure.allowed and _plan_exposure_is_eligible(
            plan_snapshot
        )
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
            exposure_snapshot_complete=lifecycle_exposure.complete,
            exposure_eligible=exposure_eligible,
            aggregate_breaker_state_complete=True,
            kill_switch_engaged=kill_switch_engaged,
            same_symbol_active_plan=lifecycle_exposure.same_symbol_active,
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
    reserved_entry: bool = False,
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
        or row["plan_state"] != ("ACTIVE" if reserved_entry else "PUBLISHED_NO_SUBMISSION")
        or snapshot["state"] != "PUBLISHED_NO_SUBMISSION"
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


def plan_contract_authority_is_valid(row: Mapping[Any, Any]) -> bool:
    """Generic immutable plan contract (replaces the one-off mixed-contract rule).

    A plan keeps executing under the authority that was active when it was
    published: that activation must name the plan's own strategy version with
    Paper-only authority. Later activations never invalidate it; only the latest
    event's kill switch (FROZEN / no Paper authority / any Live authority) does.
    """
    published_at = row.get("published_at")
    authority_at = row.get("authority_occurred_at")
    return bool(
        row.get("authority_action") in {"BASELINE", "PROMOTED", "EXPERIMENTAL", "ROLLED_BACK"}
        and row.get("authority_strategy_version_id") is not None
        and row.get("authority_strategy_version_id") == row.get("strategy_version_id")
        and row.get("paper_authority") is True
        and row.get("live_authority") is False
        and isinstance(published_at, datetime)
        and isinstance(authority_at, datetime)
        and published_at.tzinfo is not None
        and authority_at.tzinfo is not None
        and authority_at <= published_at
        and row.get("current_authority_action") != "FROZEN"
        and row.get("current_paper_authority") is True
        and row.get("current_live_authority") is False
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
    selection_rank = selection.get("selection_rank")
    limits = _object_mapping(selection["limits"])
    correlations = _object_mapping(selection["pairwise_correlations"])
    parameters = TrendPullbackParameters.from_mapping(_object_mapping(row["strategy_parameters"]))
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
        or parameters.exit_policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES
        or row["authority_action"] not in {"BASELINE", "PROMOTED", "EXPERIMENTAL", "ROLLED_BACK"}
        or not plan_contract_authority_is_valid(row)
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
        not in (_SELECTION_KEYS, _SELECTION_KEYS | _SECTOR_SELECTION_KEYS)
        or not _valid_sector_selection(selection)
        # A plan keeps the sizing/capacity contract recorded when it was planned.
        or selection.get("policy_version") not in ACCEPTED_PLAN_POLICY_VERSIONS
        or selection.get("policy_version") != plan_snapshot.get("portfolio_policy_version")
        or selection.get("selected") is not True
        or not isinstance(selection_rank, int)
        or isinstance(selection_rank, bool)
        or not 1
        <= selection_rank
        <= sizing_policy(selection["policy_version"]).active_or_pending_positions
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
        or limits != sizing_policy(selection["policy_version"]).limits_snapshot()
    ):
        return False
    feature_created = _aware_datetime(row["feature_created_at"])
    evaluation_created = _aware_datetime(row["evaluation_created_at"])
    published_at = _aware_datetime(row["published_at"])
    return feature_created <= evaluation_created <= published_at


_SELECTION_KEYS = frozenset({
    "policy_version",
    "bucket",
    "selected",
    "selection_rank",
    "reason_codes",
    "pairwise_correlations",
    "limits",
})
# Recorded only by sector-policy sessions (W-03, N-05).
_SECTOR_SELECTION_KEYS = frozenset(
    {"canonical_sector", "sector_policy_version", "positions_per_sector"}
)


def _valid_sector_selection(selection: Mapping[str, object]) -> bool:
    if "canonical_sector" not in selection:
        return True
    try:
        validate_frozen_sector(selection["canonical_sector"])
    except ValueError:
        return False
    return (
        selection.get("sector_policy_version") == SECTOR_CLASSIFICATION_POLICY
        and selection.get("positions_per_sector") == MAX_POSITIONS_PER_SECTOR
    )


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


@dataclass(frozen=True)
class _LifecycleExposure:
    """Parsed exposure facts: completeness is separate from the entry gate."""

    complete: bool
    allowed: bool
    same_symbol_active: bool = False


def _lifecycle_allows_candidate(
    row: RowMapping, plan_snapshot: Mapping[str, object], *, reserved_entry: bool = False,
) -> _LifecycleExposure:
    unavailable = _LifecycleExposure(complete=False, allowed=False)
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
        return unavailable
    values = (active_risk, active_notional, candidate_risk, candidate_notional, equity)
    if any(not value.is_finite() or value < 0 for value in values) or equity <= 0:
        return unavailable
    # W-24 coexistence rule: the candidate's own recorded version picks the limits.
    limits = claim_limits_policy(plan_snapshot.get("portfolio_policy_version"))
    allowed = all(
        (
            0 <= active_count - int(reserved_entry) < limits.active_or_pending_positions,
            same_symbol == int(reserved_entry),
            candidate_intents == int(reserved_entry),
            active_risk + (0 if reserved_entry else candidate_risk)
            <= equity * limits.portfolio_planned_risk_fraction,
            active_notional + (0 if reserved_entry else candidate_notional)
            <= equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
            not reserved_entry or (
                active_risk >= candidate_risk and active_notional >= candidate_notional
            ),
        )
    )
    if reserved_entry:
        # Recovery of an already reserved entry must match its reservation
        # exactly; any disagreement is missing context, never a mere gate.
        return _LifecycleExposure(complete=allowed, allowed=allowed)
    # A fresh candidate whose counts parsed has a complete exposure snapshot.
    # Capacity limits and an ACTIVE plan on the same symbol are entry gates.
    return _LifecycleExposure(
        complete=True,
        allowed=allowed,
        same_symbol_active=same_symbol > 0,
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
                current_price=value.current_price,
                market_value=value.market_value,
            )
        )
    return tuple(lines)


def _reconciliation_instrument_mapping(
    rows: tuple[RowMapping, ...],
) -> dict[str, UUID] | None:
    mapping: dict[str, UUID] = {}
    instrument_ids: set[UUID] = set()
    try:
        for row in rows:
            symbol = str(row["symbol"])
            instrument_id = _uuid(row["id"])
            if (
                not symbol
                or symbol != symbol.strip().upper()
                or row["asset_type"] != "EQUITY_OR_ETF"
                or row["currency"] != "USD"
                or row["is_active"] is not True
                or symbol in mapping
                or instrument_id in instrument_ids
            ):
                return None
            mapping[symbol] = instrument_id
            instrument_ids.add(instrument_id)
    except (KeyError, TypeError, ValueError):
        return None
    return mapping


def _entry_refresh_requires_broker(inputs: PaperBootstrapInputs) -> bool:
    return inputs.complete and all(
        (
            inputs.market_session_open,
            inputs.data_eligible,
            inputs.event_eligible,
            inputs.research_eligible,
            inputs.exposure_eligible,
            not inputs.kill_switch_engaged,
        )
    )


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


def _utc_now() -> datetime:
    return datetime.now(UTC)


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
