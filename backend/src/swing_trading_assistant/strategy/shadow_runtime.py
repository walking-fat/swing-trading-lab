"""Production orchestration for authority-free prospective Shadow programs.

This module deliberately accepts market-data readers and an immutable Shadow
repository, but no broker execution adapter.  A Shadow cycle can therefore
reuse the production entry/exit state machines without acquiring the ability
to submit an order.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.evaluation_only import (
    RELEASE_TABLE_EVIDENCE,
    SourceIdentity,
    evaluation_only_effective,
)
from swing_trading_assistant.execution.paper import (
    ActivationObservation,
    PaperExecutionGates,
)
from swing_trading_assistant.ingestion import (
    MarketSession,
    NormalizedDailyBar,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.paper_universe_coverage import research_population_complete
from swing_trading_assistant.persistence import PersistedOutcome
from swing_trading_assistant.persistence.evaluation_cut import resolve_bound_release
from swing_trading_assistant.planning import PaperTradePlan, PortfolioSnapshot
from swing_trading_assistant.portfolio_policy import (
    RESEARCH_SIZING_POLICY,
    PortfolioPolicyEvidence,
    PortfolioSelectionSeed,
)
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaMarketDataClient,
    AlpacaMarketDataError,
)
from swing_trading_assistant.providers.massive import MassiveClient, MassiveError
from swing_trading_assistant.strategy.backtest import RESEARCH_STARTING_CAPITAL
from swing_trading_assistant.strategy.champion_v1 import (
    Evaluation,
    Regime,
    effective_regime,
    regime_observations,
)
from swing_trading_assistant.strategy.champion_v1.models import (
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.release import StrategyRelease
from swing_trading_assistant.strategy.shadow_challenger import (
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleCursor,
    ShadowEvaluation,
    ShadowIntervalSettlementFacts,
    ShadowLifecycle,
    ShadowNomination,
    ShadowNominationDeferred,
    ShadowObservationPlan,
    ShadowOutcome,
    ShadowPendingSettlement,
    ShadowPlan,
    ShadowPlanningCommitments,
    ShadowPlanningRun,
    ShadowPlanState,
    ShadowPromotionAssessment,
    ShadowPromotionContext,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    ShadowValuationRequest,
    assess_shadow_promotion,
    shadow_canonical_json,
    shadow_evaluation_id,
    shadow_interval_evidence_hash,
    shadow_plan_id,
    shadow_planning_run_id,
)
from swing_trading_assistant.strategy.shadow_generation import (
    AUTHORITY_IDENTITY_CHANGED,
    GenerationCalendar,
    GenerationIdentityError,
    GenerationSession,
    admission_open,
    planning_calendar_reasons,
    verify_program_calendar,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    GenerationAdmissionRefused,
    GenerationManifest,
    GenerationRegistration,
)
from swing_trading_assistant.workflows.champion_daily import (
    SENSORS,
    STRATEGY_INPUT_SESSIONS,
    ChampionDailyWorkflow,
    DailyBarsSource,
)

MAX_SHADOW_SYMBOLS_PER_CYCLE = 24
MAX_SHADOW_PLANS_PER_CYCLE = 48
MAX_SHADOW_RECEIVE_DELAY = timedelta(seconds=60)
MAX_SHADOW_PROVIDER_AGE = timedelta(seconds=60)
CONSOLIDATED_MINUTE_SETTLEMENT_DELAY = timedelta(minutes=16)


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ShadowSourceEvaluation:
    """Immutable production evaluation that supplied a Shadow plan's bars."""

    evaluation_id: uuid.UUID
    instrument_id: uuid.UUID
    decision_hash: str

    def __post_init__(self) -> None:
        if self.evaluation_id.int == 0 or self.instrument_id.int == 0:
            raise ValueError("Shadow source evaluation id cannot be nil.")
        if len(self.decision_hash) != 64 or any(
            value not in "0123456789abcdef" for value in self.decision_hash
        ):
            raise ValueError("Shadow source evaluation hash must be SHA-256.")


@dataclass(frozen=True, slots=True)
class ShadowClosePlanInputs:
    source: DailyBarsSource
    base_release: StrategyRelease
    symbols: tuple[str, ...]
    universe_version: str
    universe_buckets: Mapping[str, str]
    universe_release_hash: str
    source_evaluations: Mapping[str, ShadowSourceEvaluation]
    history_sessions: tuple[MarketSession, ...]
    activation_sessions: tuple[MarketSession, MarketSession]
    portfolio: PortfolioSnapshot
    now: datetime


@dataclass(frozen=True, slots=True)
class ShadowClosePlanResult:
    status: str
    base_plans: int = 0
    challenger_plans: int = 0
    # Stable codes explaining a FAILED_CLOSED result, when one is known
    # (W-05c: SHADOW_GENERATION_AUTHORITY_IDENTITY_CHANGED). Empty otherwise.
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ShadowWorkerEvidence:
    """Exact global broker/reconciliation facts from the current preflight."""

    account_complete: bool
    account_eligible: bool
    reconciliation_complete: bool
    reconciliation_clear: bool
    bootstrap_clear: bool
    cash_eligible: bool
    exposure_eligible: bool
    broker_policy_eligible: bool
    kill_switch_engaged: bool
    checkpoint_hash: str | None


@dataclass(frozen=True, slots=True)
class ShadowPlanCycleContext:
    """Candidate-specific facts resolved from authoritative providers/storage."""

    market_session: date
    regular_window_started_at: datetime
    regular_window_ended_at: datetime
    data_eligible: bool
    event_eligible: bool
    research_eligible: bool
    cash_eligible: bool
    exposure_eligible: bool
    event_snapshot_current: bool
    mandatory_event_exit_due: bool
    event_snapshot_source_at: datetime | None = None
    event_snapshot_hash: str | None = None

    def __post_init__(self) -> None:
        start = _aware(self.regular_window_started_at, "regular_window_started_at")
        end = _aware(self.regular_window_ended_at, "regular_window_ended_at")
        if start >= end:
            raise ValueError("Shadow plan cycle context is invalid.")
        if (self.event_snapshot_source_at is None) != (self.event_snapshot_hash is None):
            raise ValueError("Shadow event snapshot identity is incomplete.")
        if self.event_snapshot_source_at is not None:
            source_at = _aware(self.event_snapshot_source_at, "event_snapshot_source_at")
            if source_at > end or self.event_snapshot_hash is None:
                raise ValueError("Shadow event snapshot identity is invalid.")
            if len(self.event_snapshot_hash) != 64 or any(
                character not in "0123456789abcdef" for character in self.event_snapshot_hash
            ):
                raise ValueError("Shadow event snapshot identity is invalid.")


@dataclass(frozen=True, slots=True)
class ShadowObservationCycleResult:
    status: str
    observed: int = 0
    pending: int = 0
    # Fixed reason codes (sorted, bounded) explaining FAILED_CLOSED; never messages.
    failure_reasons: tuple[str, ...] = ()


class ShadowIntervalEvidenceError(RuntimeError):
    """A redacted, retryable interval-evidence read failure."""


class ShadowObservationFailedClosed(RuntimeError):
    """The Shadow observer failed closed; carries fixed reason codes only."""

    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        super().__init__("Shadow observation evidence failed closed.")
        self.reason_codes = reason_codes


_SHADOW_REASON_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
MAX_SHADOW_FAILURE_REASONS = 8


def shadow_failure_reasons(values: Sequence[str]) -> tuple[str, ...]:
    """Sorted, de-duplicated, bounded fixed codes; anything else is dropped."""
    codes = sorted(
        {
            value
            for value in values
            if isinstance(value, str) and _SHADOW_REASON_CODE.fullmatch(value)
        }
    )
    if len(codes) > MAX_SHADOW_FAILURE_REASONS:
        codes = [*codes[: MAX_SHADOW_FAILURE_REASONS - 1], "SHADOW_FAILURE_REASONS_TRUNCATED"]
    return tuple(codes)


def shadow_interval_failure_reason(error: BaseException) -> str:
    """Classify an interval-read failure by its own fixed code or class only."""
    current: BaseException | None = error
    for _ in range(4):
        if current is None:
            break
        code = getattr(current, "reason_code", None)
        if isinstance(code, str) and _SHADOW_REASON_CODE.fullmatch(code):
            return code
        current = current.__cause__ or current.__context__
    current = error
    for _ in range(4):
        if current is None:
            break
        if isinstance(current, MassiveError):
            return "SHADOW_MASSIVE_MINUTE_UNAVAILABLE"
        if isinstance(current, AlpacaMarketDataError):
            return "SHADOW_ALPACA_INTERVAL_UNAVAILABLE"
        current = current.__cause__ or current.__context__
    if isinstance(error, ValueError):
        return "SHADOW_INTERVAL_VALUE_INVALID"
    return "SHADOW_INTERVAL_EVIDENCE_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class ShadowIntervalEvidence:
    """Provider-attributed interval facts ending at one historical cutoff."""

    snapshot: AlpacaActivationSnapshot
    cutoff_at: datetime
    started_at: datetime
    low_trade: Decimal
    min_ask: Decimal
    min_ask_at: datetime
    provider: str
    feed: str
    market_coverage: str
    page_hashes: tuple[str, ...]
    event_hashes: tuple[str, ...]
    event_count: int
    evidence_hash: str


class ShadowObservationRepository(Protocol):
    """Read/write evidence only; deliberately excludes nomination and promotion."""

    def pending_valuation_requests(
        self, *, now: datetime
    ) -> tuple[ShadowValuationRequest, ...]: ...

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool: ...

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]: ...

    def append_cycle_facts(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowLifecycle: ...

    def capture_realtime_cycle(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement: ...

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]: ...

    def finalize_cycle(
        self, *, raw_cycle_id: uuid.UUID, settlement: ShadowIntervalSettlementFacts
    ) -> ShadowLifecycle: ...


class ShadowRepository(ShadowObservationRepository, Protocol):
    def pending_valuation_requests(
        self, *, now: datetime
    ) -> tuple[ShadowValuationRequest, ...]: ...

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool: ...

    def next_nomination(self, *, now: datetime) -> ShadowNomination | None: ...

    def nominate_program(self, nomination: ShadowNomination) -> FrozenShadowProgram | None: ...

    def active_program(self) -> FrozenShadowProgram | None: ...

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]: ...

    def generation_calendar(self, generation_id: uuid.UUID) -> GenerationCalendar: ...

    def generation_closed_sessions(
        self, generation_id: uuid.UUID, *, as_of: datetime
    ) -> frozenset[date]: ...

    def append_plan(self, plan: ShadowPlan, *, created_at: datetime) -> bool: ...

    def completed_planning_pair(
        self, *, program_id: uuid.UUID, signal_session: date
    ) -> (
        tuple[tuple[ShadowPlanningRun, ...], tuple[ShadowEvaluation, ...], tuple[ShadowPlan, ...]]
        | None
    ): ...

    def persist_planning_pair(
        self,
        *,
        runs: tuple[ShadowPlanningRun, ...],
        evaluations: tuple[ShadowEvaluation, ...],
        plans: tuple[ShadowPlan, ...],
        created_at: datetime,
    ) -> tuple[int, int]: ...

    def planning_commitments(
        self,
        *,
        program_id: uuid.UUID,
        cohort: ShadowCohort,
        signal_session: date,
        as_of: datetime,
    ) -> ShadowPlanningCommitments: ...

    def pending_plans(self, *, now: datetime) -> tuple[ShadowPlan, ...]: ...

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]: ...

    def expire_waiting_plans(self, *, now: datetime) -> int: ...

    def append_cycle_facts(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowLifecycle: ...

    def capture_realtime_cycle(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement: ...

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]: ...

    def finalize_cycle(
        self,
        *,
        raw_cycle_id: uuid.UUID,
        settlement: ShadowIntervalSettlementFacts,
    ) -> ShadowLifecycle: ...

    def assessment_input(
        self, *, program_id: uuid.UUID, now: datetime
    ) -> tuple[tuple[ShadowOutcome, ...], ShadowPromotionContext] | None: ...

    def persist_assessment(self, assessment: ShadowPromotionAssessment) -> bool: ...


class ShadowPlanContextSource(Protocol):
    def context_for_plan(
        self, *, plan: ShadowObservationPlan, now: datetime
    ) -> ShadowPlanCycleContext | None: ...


class ShadowBatchQuoteSource(Protocol):
    def activation_snapshots(
        self, symbols: Sequence[str]
    ) -> dict[str, AlpacaActivationSnapshot]: ...


class ShadowIntervalSource(Protocol):
    def valuation_marks(
        self, *, requests: Sequence[ShadowValuationRequest], queried_at: datetime
    ) -> tuple[ShadowValuationMark, ...]: ...

    def realtime_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None: ...

    def interval_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None: ...


class ProviderShadowIntervalSource:
    """Build bounded, source-bound interval evidence from read-only providers."""

    def __init__(
        self,
        *,
        alpaca: AlpacaMarketDataClient,
        massive: MassiveClient,
        consolidated_settlement_delay: timedelta = CONSOLIDATED_MINUTE_SETTLEMENT_DELAY,
    ) -> None:
        if not timedelta(minutes=1) <= consolidated_settlement_delay <= timedelta(minutes=30):
            raise ValueError("Shadow consolidated settlement delay is invalid.")
        self._alpaca = alpaca
        self._massive = massive
        self._settlement_delay = consolidated_settlement_delay

    def valuation_marks(
        self, *, requests: Sequence[ShadowValuationRequest], queried_at: datetime
    ) -> tuple[ShadowValuationMark, ...]:
        """Read exact historical prices without advancing an execution lifecycle."""
        if not requests:
            return ()
        point = requests[0].point_at
        symbols = tuple(dict.fromkeys(request.symbol for request in requests))
        if len(symbols) > MAX_SHADOW_SYMBOLS_PER_CYCLE or any(
            request.point_at != point for request in requests
        ):
            raise ValueError("Shadow valuations require one bounded historical point per batch.")
        queried = _aware(queried_at, "valuation queried_at")
        if queried < point:
            raise ValueError("Shadow valuation cannot query a future point.")
        start = point - timedelta(seconds=60)
        response = self._alpaca.interval_trades(symbols, start=start, end=point)
        if (
            not response.complete
            or response.started_at != start
            or response.ended_at != point
            or set(response.symbols) != set(symbols)
            or response.page_count != len(response.page_hashes)
        ):
            return ()
        marks = []
        for request in requests:
            trades = response.trades.get(request.symbol, ())
            if not trades or any(
                trade.symbol != request.symbol
                or not start <= _aware(trade.trade_at, "valuation trade_at") <= point
                for trade in trades
            ):
                continue
            latest = max(trades, key=lambda trade: (trade.trade_at, trade.trade_id))
            marks.append(
                ShadowValuationMark(
                    program_id=request.program_id,
                    instrument_id=request.instrument_id,
                    symbol=request.symbol,
                    point_at=point,
                    price=latest.price,
                    trade_at=latest.trade_at,
                    requested_start=start,
                    requested_end=point,
                    provider="ALPACA_MARKET_DATA",
                    feed=response.feed,
                    page_hashes=response.page_hashes,
                    source_hash=response.source_hash,
                    queried_at=queried,
                )
            )
        return tuple(marks)

    def realtime_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        """Freeze the most recent fully closed IEX minute before delayed settlement."""
        observed = _aware(observed_until, "observed_until")
        if cursor.lifecycle.state not in {
            ShadowPlanState.OPEN,
            ShadowPlanState.REDUCED,
        }:
            return None
        ended_at = min(_completed_minute_boundary(observed), context.regular_window_ended_at)
        started_at = (
            cursor.lifecycle.last_evidence_cutoff_at
            if cursor.lifecycle.last_evidence_cutoff_at is not None
            and cursor.lifecycle.last_evidence_cutoff_at.date() == context.market_session
            else context.regular_window_started_at
        )
        if ended_at <= started_at:
            return None
        return self._read_evidence(
            cursor=cursor,
            started_at=started_at,
            ended_at=ended_at,
            consolidated_minutes=False,
        )

    def interval_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        observed = _aware(observed_until, "observed_until")
        lifecycle = cursor.lifecycle
        if lifecycle.state not in {
            ShadowPlanState.ENTRY_PENDING,
            ShadowPlanState.OPEN,
            ShadowPlanState.REDUCED,
        }:
            return None
        if (
            lifecycle.last_evidence_cutoff_at is not None
            and lifecycle.last_evidence_cutoff_at.date() == context.market_session
        ):
            started_at = lifecycle.last_evidence_cutoff_at
        else:
            started_at = context.regular_window_started_at
        is_position = lifecycle.state in {
            ShadowPlanState.OPEN,
            ShadowPlanState.REDUCED,
        }
        ended_at = (
            _completed_minute_boundary(observed - self._settlement_delay)
            if is_position
            else min(observed, context.regular_window_ended_at)
        )
        ended_at = min(ended_at, context.regular_window_ended_at)
        if ended_at <= started_at:
            return None
        return self._read_evidence(
            cursor=cursor,
            started_at=started_at,
            ended_at=ended_at,
            consolidated_minutes=is_position,
        )

    def _read_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        started_at: datetime,
        ended_at: datetime,
        consolidated_minutes: bool,
    ) -> ShadowIntervalEvidence | None:
        """Read a fixed interval, optionally adding delayed minute coverage."""
        symbol = cursor.plan.paper_plan.symbol
        try:
            trades = self._alpaca.interval_trades((symbol,), start=started_at, end=ended_at)
            quotes = self._alpaca.interval_quotes((symbol,), start=started_at, end=ended_at)
        except (AlpacaMarketDataError, ValueError) as error:
            raise ShadowIntervalEvidenceError(
                "Shadow Alpaca interval evidence is unavailable."
            ) from error
        symbol_trades = trades.trades[symbol]
        symbol_quotes = quotes.quotes[symbol]
        if not symbol_trades or not symbol_quotes:
            return None
        latest_trade = symbol_trades[-1]
        latest_quote = symbol_quotes[-1]
        min_ask_quote = min(symbol_quotes, key=lambda item: (item.ask, item.quote_at))
        low_trade = min(item.price for item in symbol_trades)
        provider = "ALPACA_MARKET_DATA"
        feed = trades.feed
        market_coverage = "IEX" if trades.feed == "iex" else "CONSOLIDATED"
        page_hashes = (*trades.page_hashes, *quotes.page_hashes)
        event_hashes: tuple[str, ...] = (
            _canonical_hash({"kind": "TRADES", "source_hash": trades.source_hash}),
            _canonical_hash({"kind": "QUOTES", "source_hash": quotes.source_hash}),
        )
        event_count = len(symbol_trades) + len(symbol_quotes)
        if consolidated_minutes:
            # Query complete minute envelopes ending before the settled cutoff.
            # The first envelope may include pre-interval trades and therefore
            # only makes the synthetic Challenger result more conservative.
            try:
                minute = self._massive.minute_bars_response(
                    symbol,
                    start=started_at.replace(second=0, microsecond=0),
                    end=ended_at - timedelta(milliseconds=1),
                )
            except (MassiveError, ValueError) as error:
                raise ShadowIntervalEvidenceError(
                    "Shadow consolidated minute evidence is unavailable."
                ) from error
            expected_minutes = _minute_starts(started_at, ended_at)
            actual_minutes = tuple(item.started_at for item in minute.bars)
            if actual_minutes != expected_minutes:
                # Massive legitimately omits no-trade minutes; without a
                # consolidated quote/tick entitlement that gap is unprovable.
                return None
            low_trade = min(item.low for item in minute.bars)
            provider = "ALPACA_MARKET_DATA+MASSIVE"
            feed = f"{trades.feed}+massive-consolidated-minute"
            market_coverage = "CONSOLIDATED_MINUTE"
            page_hashes = (*page_hashes, minute.response_hash)
            event_hashes = (
                *event_hashes,
                _canonical_hash({"kind": "CONSOLIDATED_MINUTE", "source_hash": minute.source_hash}),
            )
            event_count += len(minute.bars)
        if not 0 < len(page_hashes) <= 48:
            return None
        snapshot = AlpacaActivationSnapshot(
            symbol=symbol,
            feed=trades.feed,
            bid=latest_quote.bid,
            ask=latest_quote.ask,
            last_trade=latest_trade.price,
            quote_at=latest_quote.quote_at,
            trade_at=latest_trade.trade_at,
            quote_conditions=latest_quote.conditions,
            trade_conditions=latest_trade.conditions,
        )
        evidence_hash = shadow_interval_evidence_hash(
            provider=provider,
            feed=feed,
            market_coverage=market_coverage,
            requested_start=started_at,
            requested_end=ended_at,
            page_hashes=page_hashes,
            event_hashes=event_hashes,
            event_count=event_count,
            low_trade=low_trade,
            min_ask=min_ask_quote.ask,
            min_ask_at=min_ask_quote.quote_at,
        )
        return ShadowIntervalEvidence(
            snapshot=snapshot,
            cutoff_at=ended_at,
            started_at=started_at,
            low_trade=low_trade,
            min_ask=min_ask_quote.ask,
            min_ask_at=min_ask_quote.quote_at,
            provider=provider,
            feed=feed,
            market_coverage=market_coverage,
            page_hashes=page_hashes,
            event_hashes=event_hashes,
            event_count=event_count,
            evidence_hash=evidence_hash,
        )


def _completed_minute_boundary(value: datetime) -> datetime:
    current = _aware(value, "minute boundary")
    return current.replace(second=0, microsecond=0)


def _minute_starts(started_at: datetime, ended_at: datetime) -> tuple[datetime, ...]:
    current = _aware(started_at, "started_at").replace(second=0, microsecond=0)
    end = _aware(ended_at, "ended_at")
    values: list[datetime] = []
    while current < end:
        values.append(current)
        current += timedelta(minutes=1)
    return tuple(values)


class PostgresShadowSourceEvaluationReader:
    """Resolve one exact full-population production release into immutable sources.

    100 members for a legacy release; a W-34 wide release under its complete-
    release rule. Every program of a generation reads the same release.
    """

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def read(
        self,
        *,
        release: StrategyRelease,
        signal_session: date,
        universe_version: str,
        universe_release_hash: str,
        symbols: tuple[str, ...],
        universe_buckets: Mapping[str, str],
    ) -> Mapping[str, ShadowSourceEvaluation] | None:
        if (
            not symbols
            or len(set(symbols)) != len(symbols)
            or set(universe_buckets) != set(symbols)
        ):
            return None
        part_b = evaluation_only_effective(signal_session)
        with self._factory.begin() as session:
            if part_b:
                # W-47 Part B (19.3, 19.9.2): only this identity's own bound release, in
                # either table; never another identity's, never an unbound row.
                bound = resolve_bound_release(
                    session, SourceIdentity.for_release(release, signal_session),
                    signal_session,
                )
                if not bound.resolved or bound.release is None:
                    return None
                release_rows: tuple[Mapping[Any, Any], ...] = (
                    {
                        **bound.release,
                        "evidence": bound.release_table == RELEASE_TABLE_EVIDENCE,
                    },
                ) if bound.release["decision_hash"] == universe_release_hash else ()
            else:
                release_rows = tuple(
                    dict(row) for row in session.execute(
                        text(
                            """
                            SELECT target_size, core_count, dynamic_count,
                                   decision_hash, selection_snapshot,
                                   paper_authority, live_authority, complete,
                                   operational_usable, policy_version
                            FROM paper_universe_releases
                            WHERE signal_session=:signal_session
                              AND decision_hash=:decision_hash
                            """
                        ),
                        {
                            "signal_session": signal_session,
                            "decision_hash": universe_release_hash,
                        },
                    )
                    .mappings()
                    .all()
                )
            rows = tuple(
                session.execute(
                    text(
                        """
                        SELECT evaluation.id, evaluation.instrument_id,
                               evaluation.decision_hash, evaluation.status,
                               evaluation.decision_snapshot, instrument.symbol
                        FROM strategy_evaluations evaluation
                        JOIN strategy_versions strategy
                          ON strategy.id=evaluation.strategy_version_id
                        JOIN instruments instrument
                          ON instrument.id=evaluation.instrument_id
                        WHERE strategy.strategy_id=:strategy_id
                          AND strategy.version=:strategy_version
                          AND strategy.parameter_hash=:parameter_hash
                          AND evaluation.signal_session=:signal_session
                          AND (NOT :part_b OR strategy.code_hash=:code_hash)
                        ORDER BY instrument.symbol
                        """
                    ),
                    {
                        "strategy_id": release.strategy_id,
                        "strategy_version": release.version,
                        "parameter_hash": release.parameter_hash,
                        "signal_session": signal_session,
                        "part_b": part_b,
                        "code_hash": release.code_hash,
                    },
                )
                .mappings()
                .all()
            )
        if len(release_rows) != 1:
            return None
        authority = release_rows[0]
        if authority.get("evidence"):
            # B-3 reader predicate for an evidence row: disabled entry authority, no Live.
            authority_valid = (
                authority.get("entry_authority_state") == "DISABLED"
                and authority["selection_snapshot"].get("live_authority") is False
            )
        else:
            authority_valid = (
                authority["paper_authority"] is True and authority["live_authority"] is False
            )
        snapshot = authority["selection_snapshot"]
        if not isinstance(snapshot, dict):
            return None
        members = tuple(snapshot.get("core_symbols", ())) + tuple(
            item.get("symbol")
            for item in snapshot.get("dynamic_members", ())
            if isinstance(item, dict)
        )
        # A full research population of the release's own policy: 100 members
        # (legacy) or a wide release under its complete-release rule (W-34).
        if (
            not authority_valid
            or not research_population_complete(authority)
            or authority["core_count"] + authority["dynamic_count"] != len(members)
            or snapshot.get("signal_session") != signal_session.isoformat()
            or snapshot.get("base_universe_version") is None
            or set(members) != set(symbols)
            or len(members) != len(set(members))
            or len(rows) != len(members)
        ):
            return None
        result: dict[str, ShadowSourceEvaluation] = {}
        for row in rows:
            symbol = str(row["symbol"])
            decision_snapshot = row["decision_snapshot"]
            features = (
                decision_snapshot.get("features") if isinstance(decision_snapshot, dict) else None
            )
            universe = features.get("universe") if isinstance(features, dict) else None
            if (
                symbol not in universe_buckets
                or symbol in result
                or row["status"] == "QUARANTINED"
                or not isinstance(decision_snapshot, dict)
                or _canonical_hash(decision_snapshot) != row["decision_hash"]
                or decision_snapshot.get("strategy_id") != release.strategy_id
                or decision_snapshot.get("strategy_version") != release.version
                or decision_snapshot.get("parameter_hash") != release.parameter_hash
                or (part_b and decision_snapshot.get("code_hash") != release.code_hash)
                or not isinstance(universe, dict)
                or universe.get("version") != universe_version
                or universe.get("bucket") != universe_buckets[symbol]
            ):
                return None
            result[symbol] = ShadowSourceEvaluation(
                evaluation_id=row["id"],
                instrument_id=row["instrument_id"],
                decision_hash=str(row["decision_hash"]),
            )
        return result if set(result) == set(symbols) else None


def _generation_session(value: MarketSession) -> GenerationSession:
    return GenerationSession(value.session_date, value.open_at, value.close_at)


class ShadowClosePlanner:
    """Create independent cohort plans from one daily data cut.

    A legacy program pairs BASE and CHALLENGER; each program of an open
    generation plans its own single cohort on its own frozen USD 100,000 ledger.
    Every program sees the same population, sizing and 15-slot/risk envelope.
    """

    def __init__(self, repository: ShadowRepository) -> None:
        self._repository = repository

    def run(self, inputs: ShadowClosePlanInputs) -> ShadowClosePlanResult:
        now = _aware(inputs.now, "now")
        programs = self._repository.planning_programs()
        if not programs:
            return ShadowClosePlanResult(status="IDLE")
        results = tuple(self._run_program(program, inputs, now) for program in programs)
        statuses = {result.status for result in results}
        status = (
            "FAILED_CLOSED" if "FAILED_CLOSED" in statuses
            else "COMPLETE" if "COMPLETE" in statuses
            else "IDLE"
        )
        return ShadowClosePlanResult(
            status=status,
            base_plans=sum(result.base_plans for result in results),
            challenger_plans=sum(result.challenger_plans for result in results),
            reason_codes=tuple(sorted({
                code for result in results for code in result.reason_codes
            })),
        )

    def _generation_reasons(
        self, program: FrozenShadowProgram, inputs: ShadowClosePlanInputs
    ) -> tuple[str, ...] | None:
        """None: outside the admission window. (): plan. Codes: fail closed."""
        assert program.generation_id is not None
        try:
            calendar = self._repository.generation_calendar(program.generation_id)
            verify_program_calendar(program, calendar)
        except GenerationIdentityError:
            return ("SHADOW_GENERATION_IDENTITY_INVALID",)
        signal = inputs.history_sessions[-1]
        # N-09: frozen dates with a confirmed full-exchange closure known at
        # this planning cut are skipped by the activation clock. A repository
        # without closure support exempts nothing (any closure stays drift).
        closed_sessions = getattr(self._repository, "generation_closed_sessions", None)
        closed: frozenset[date] = (
            frozenset() if closed_sessions is None
            else closed_sessions(program.generation_id, as_of=_aware(inputs.now, "now"))
        )
        if not admission_open(calendar, signal.session_date, closed):
            return None
        return planning_calendar_reasons(
            calendar,
            signal=_generation_session(signal),
            activation=tuple(_generation_session(item) for item in inputs.activation_sessions),
            closed=closed,
        )

    def _run_program(
        self, program: FrozenShadowProgram, inputs: ShadowClosePlanInputs, now: datetime
    ) -> ShadowClosePlanResult:
        # For a generation program the base release is the frozen active
        # authority recorded at registration (the source population); any
        # mid-run change of that identity fails closed (N-02) and says so
        # (W-05c). A legacy pair keeps its bare FAILED_CLOSED.
        if (
            inputs.base_release.strategy_id != program.strategy_id
            or inputs.base_release.version != program.base_strategy_version
            or inputs.base_release.parameter_hash != program.base_parameter_hash
        ):
            return ShadowClosePlanResult(
                status="FAILED_CLOSED",
                reason_codes=(AUTHORITY_IDENTITY_CHANGED,) if program.is_generation else (),
            )
        if set(inputs.source_evaluations) != set(inputs.symbols):
            return ShadowClosePlanResult(status="FAILED_CLOSED")
        signal_session = inputs.history_sessions[-1].session_date
        # A program frozen after this session's close (but before the planner's
        # cut) holds out only later sessions; this one is pre-holdout, not evidence.
        if (
            signal_session < program.holdout_started_on
            or signal_session > program.holdout_planning_ends_on
        ):
            return ShadowClosePlanResult(status="IDLE")
        if program.is_generation:
            reasons = self._generation_reasons(program, inputs)
            if reasons is None:
                return ShadowClosePlanResult(status="IDLE")
            if reasons:
                return ShadowClosePlanResult(status="FAILED_CLOSED")
        completed = self._repository.completed_planning_pair(
            program_id=program.id, signal_session=signal_session
        )
        if completed is not None:
            runs, evaluations, plans = completed
            if any(
                run.expected_symbols != tuple(sorted(inputs.symbols))
                or run.universe_release_hash != inputs.universe_release_hash
                for run in runs
            ):
                raise RuntimeError("Completed Shadow pair has different source population.")
            for evaluation in evaluations:
                source = inputs.source_evaluations[evaluation.symbol]
                snapshot = evaluation.decision_snapshot
                features = snapshot["evaluation"]
                if not isinstance(features, Mapping):
                    raise RuntimeError("Completed Shadow pair source context is malformed.")
                decision = features["decision_snapshot"]
                if not isinstance(decision, Mapping):
                    raise RuntimeError("Completed Shadow pair source context is malformed.")
                universe = decision["universe"]
                if (
                    evaluation.instrument_id != source.instrument_id
                    or snapshot["source_strategy_evaluation"]
                    != {"id": str(source.evaluation_id), "decision_hash": source.decision_hash}
                    or not isinstance(universe, Mapping)
                    or universe["version"] != inputs.universe_version
                    or universe["bucket"] != inputs.universe_buckets[evaluation.symbol]
                ):
                    raise RuntimeError("Completed Shadow pair has different immutable sources.")
            return ShadowClosePlanResult(
                status="COMPLETE",
                base_plans=sum(plan.cohort is ShadowCohort.BASE for plan in plans),
                challenger_plans=sum(plan.cohort is ShadowCohort.CHALLENGER for plan in plans),
            )

        challenger_parameters = TrendPullbackParameters.from_mapping(program.challenger_parameters)
        challenger_release = StrategyRelease(
            strategy_id=program.strategy_id,
            version=f"shadow-{program.challenger_parameter_hash[:20]}",
            parameter_hash=program.challenger_parameter_hash,
            code_hash=inputs.base_release.code_hash,
            parameters=challenger_parameters,
        )
        paired_runs: list[ShadowPlanningRun] = []
        paired_evaluations: list[ShadowEvaluation] = []
        paired_plans: list[ShadowPlan] = []
        releases = {
            ShadowCohort.BASE: inputs.base_release,
            ShadowCohort.CHALLENGER: challenger_release,
        }
        for cohort in program.cohorts:
            release = releases[cohort]
            commitments = self._repository.planning_commitments(
                program_id=program.id,
                cohort=cohort,
                signal_session=signal_session,
                as_of=now,
            )
            collector = ShadowPlanningCollector(
                program=program,
                cohort=cohort,
                parameter_hash=release.parameter_hash,
                source_evaluations=inputs.source_evaluations,
                universe_buckets=inputs.universe_buckets,
                universe_release_hash=inputs.universe_release_hash,
                market_calendar_hash=program.market_calendar_hash,
                planning_policy_hash=program.planning_policy_hash,
                commitments=commitments,
            )
            # Shadow sizing is pinned to the research policy (W-24 never applies).
            summary = ChampionDailyWorkflow(
                inputs.source, collector, release=release,
                sizing_policy=RESEARCH_SIZING_POLICY,
            ).run(
                symbols=inputs.symbols,
                universe_version=inputs.universe_version,
                universe_buckets=inputs.universe_buckets,
                history_sessions=inputs.history_sessions,
                activation_sessions=inputs.activation_sessions,
                # Candidate sizing is intentionally fixed to the same research
                # account used by PLAN_ONLY and replay.  The evolving cohort
                # ledger constrains acceptance only through the seed below.
                portfolio=PortfolioSnapshot(
                    equity=RESEARCH_STARTING_CAPITAL,
                    settled_unreserved_cash=RESEARCH_STARTING_CAPITAL,
                ),
                now=now,
                portfolio_selection_seed=PortfolioSelectionSeed(
                    active_plan_count=commitments.active_plan_count,
                    committed_risk=commitments.committed_risk,
                    committed_notional=commitments.committed_notional,
                    equity=commitments.equity,
                    available_cash=commitments.available_cash,
                    available_buying_power=commitments.available_buying_power,
                    policy_evidence=commitments.policy_evidence,
                ),
            )
            if summary.quarantined or summary.submission_attempted:
                return ShadowClosePlanResult(status="FAILED_CLOSED")
            ordered_evaluations = tuple(
                collector.evaluations[symbol] for symbol in sorted(collector.evaluations)
            )
            plans = tuple(sorted(collector.plans, key=lambda plan: plan.selection_rank))
            run = ShadowPlanningRun(
                id=shadow_planning_run_id(
                    program_id=program.id,
                    cohort=cohort,
                    signal_session=signal_session,
                ),
                program_id=program.id,
                cohort=cohort,
                signal_session=signal_session,
                universe_release_hash=inputs.universe_release_hash,
                market_calendar_hash=program.market_calendar_hash,
                planning_policy_hash=program.planning_policy_hash,
                starting_ledger_hash=commitments.ledger_hash,
                starting_ledger_snapshot=commitments.ledger_snapshot,
                sensor_bar_hashes=collector.sensor_bar_hashes,
                expected_symbols=tuple(sorted(collector.evaluations)),
                evaluation_hashes=tuple(
                    evaluation.decision_hash for evaluation in ordered_evaluations
                ),
                selected_plan_hashes=tuple(plan.paper_plan.decision_hash for plan in plans),
            )
            paired_runs.append(run)
            paired_evaluations.extend(ordered_evaluations)
            paired_plans.extend(plans)
        base_count, challenger_count = self._repository.persist_planning_pair(
            runs=tuple(paired_runs),
            evaluations=tuple(paired_evaluations),
            plans=tuple(paired_plans),
            created_at=now,
        )
        return ShadowClosePlanResult(
            status="COMPLETE",
            base_plans=base_count,
            challenger_plans=challenger_count,
        )


class PostgresShadowCloseCoordinator:
    """Join the completed Champion population to one Shadow planning pass."""

    def __init__(
        self,
        *,
        repository: ShadowRepository,
        sources: PostgresShadowSourceEvaluationReader,
        factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._repository = repository
        self._planner = ShadowClosePlanner(repository)
        self._sources = sources
        self._factory = factory

    def run_from_published_cut(
        self,
        *,
        base_release: StrategyRelease,
        symbols: tuple[str, ...],
        universe_version: str,
        universe_buckets: Mapping[str, str],
        universe_release_hash: str,
        history_sessions: tuple[MarketSession, ...],
        activation_sessions: tuple[MarketSession, MarketSession],
        now: datetime,
    ) -> ShadowClosePlanResult:
        """Plan a session whose Champion output was published by an earlier cycle.

        The bars are rebuilt from the durable Champion cut, never re-pulled from
        the provider, so a revision after the cut cannot reach Shadow evidence.
        A completed pair is only re-validated (idempotent); the cut is built
        lazily, on the first bar request.
        """
        if self._factory is None:
            raise RuntimeError("Shadow catch-up planning requires a database session factory.")
        source = PublishedChampionCutSource(
            factory=self._factory, release=base_release, symbols=symbols,
            history_sessions=history_sessions,
        )
        try:
            return self.run(
                source=source, base_release=base_release, symbols=symbols,
                universe_version=universe_version, universe_buckets=universe_buckets,
                universe_release_hash=universe_release_hash,
                history_sessions=history_sessions, activation_sessions=activation_sessions,
                now=now,
            )
        finally:
            source.close()

    def run(
        self,
        *,
        source: DailyBarsSource,
        base_release: StrategyRelease,
        symbols: tuple[str, ...],
        universe_version: str,
        universe_buckets: Mapping[str, str],
        universe_release_hash: str,
        history_sessions: tuple[MarketSession, ...],
        activation_sessions: tuple[MarketSession, MarketSession],
        now: datetime,
    ) -> ShadowClosePlanResult:
        if not self._repository.planning_programs():
            return ShadowClosePlanResult(status="IDLE")
        source_evaluations = self._sources.read(
            release=base_release,
            signal_session=history_sessions[-1].session_date,
            universe_version=universe_version,
            universe_release_hash=universe_release_hash,
            symbols=symbols,
            universe_buckets=universe_buckets,
        )
        if source_evaluations is None:
            return ShadowClosePlanResult(status="FAILED_CLOSED")
        return self._planner.run(
            ShadowClosePlanInputs(
                source=source,
                base_release=base_release,
                symbols=symbols,
                universe_version=universe_version,
                universe_buckets=universe_buckets,
                universe_release_hash=universe_release_hash,
                source_evaluations=source_evaluations,
                history_sessions=history_sessions,
                activation_sessions=activation_sessions,
                # The planner ignores actual Champion capital and hydrates each
                # cohort from its own frozen ledger. A syntactically valid
                # snapshot is supplied only to keep this boundary explicit.
                portfolio=PortfolioSnapshot(Decimal("1"), Decimal("0")),
                now=now,
            )
        )


class PublishedChampionCutSource:
    """The exact close-time Champion cut of a published session, from durable rows.

    Every candidate's 252 bars are pinned to the hashes in its published
    evaluation. Sensor bars are the latest durable rows at the publish time
    (later provider revisions are excluded) and must reproduce the published
    regime and regime history. Anything else raises ShadowEvidenceError: Shadow
    then fails closed for the session instead of planning on different data.
    """

    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        release: StrategyRelease,
        symbols: tuple[str, ...],
        history_sessions: tuple[MarketSession, ...],
    ) -> None:
        self._factory = factory
        self._release = release
        self._symbols = symbols
        self._history = history_sessions[-252:]
        self._window = (self._history[0].session_date, self._history[-1].session_date)
        self._session: Session | None = None
        self._responses: dict[str, MassiveDailyBarsResponse] = {}
        self._frozen: DailyBarsSource | None = None

    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse:
        from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

        if (start, end) != self._window:
            raise ShadowEvidenceError("Shadow requested bars outside the published Champion cut.")
        if self._frozen is None:
            self._frozen = self._load()
        if symbol not in self._responses:
            self._responses[symbol] = self._frozen.daily_bars_response(symbol, start, end)
        return self._responses[symbol]

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    def _load(self) -> DailyBarsSource:
        from swing_trading_assistant.strategy.shadow_planning_replay import FrozenDailyBarsSource
        from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

        if len(self._history) != 252:
            raise ShadowEvidenceError("The published Champion cut needs 252 sessions.")
        self._session = self._factory()
        rows = self._session.execute(
            text(
                """
                SELECT instrument.symbol, evaluation.decision_snapshot, evaluation.created_at
                FROM strategy_evaluations evaluation
                JOIN strategy_versions strategy ON strategy.id=evaluation.strategy_version_id
                JOIN instruments instrument ON instrument.id=evaluation.instrument_id
                WHERE strategy.strategy_id=:strategy_id
                  AND strategy.version=:strategy_version
                  AND strategy.parameter_hash=:parameter_hash
                  AND evaluation.signal_session=:signal_session
                  AND instrument.symbol=ANY(:symbols)
                """
            ),
            {
                "strategy_id": self._release.strategy_id,
                "strategy_version": self._release.version,
                "parameter_hash": self._release.parameter_hash,
                "signal_session": self._window[1],
                "symbols": list(self._symbols),
            },
        ).mappings().all()
        expected: dict[str, tuple[str, ...]] = {}
        regimes: set[object] = set()
        histories: set[str] = set()
        for row in rows:
            snapshot = row["decision_snapshot"]
            features = snapshot.get("features") if isinstance(snapshot, dict) else None
            hashes = snapshot.get("bar_content_hashes") if isinstance(snapshot, dict) else None
            if (
                not isinstance(features, dict) or not isinstance(hashes, list)
                or len(hashes) != 252 or any(not isinstance(item, str) for item in hashes)
                or not isinstance(features.get("regime_history"), list)
            ):
                raise ShadowEvidenceError("A published Champion evaluation lacks its cut.")
            expected[row["symbol"]] = tuple(hashes)
            regimes.add(snapshot.get("effective_regime"))
            histories.add(json.dumps(features["regime_history"], sort_keys=True))
        if (
            len(rows) != len(self._symbols) or set(expected) != set(self._symbols)
            or len(regimes) != 1 or len(histories) != 1
        ):
            raise ShadowEvidenceError("The published Champion population is incomplete.")
        cut = max(row["created_at"] for row in rows)
        frozen = FrozenDailyBarsSource(session=self._session, as_of=cut, expected_hashes=expected)
        sensors = {
            symbol: [
                item.bar for item in normalize_massive_daily_bars(
                    frozen.daily_bars_response(symbol, *self._window),
                    expected_sessions=self._history, ingested_at=cut,
                )
            ][-STRATEGY_INPUT_SESSIONS:]
            for symbol in SENSORS
        }
        regime = effective_regime(sensors["SPY"], sensors["QQQ"], sensors["XLK"])
        history = [
            {
                "session": observation.session.isoformat(),
                "predicates": list(observation.predicates),
                "score": observation.score,
                "raw_regime": observation.raw_regime.value,
            }
            for observation in regime_observations(sensors["SPY"], sensors["QQQ"], sensors["XLK"])
        ]
        if (
            regime is None or {regime.value} != regimes
            or {json.dumps(history, sort_keys=True)} != histories
        ):
            raise ShadowEvidenceError("Rebuilt sensor bars do not reproduce the published regime.")
        return frozen


class ShadowPlanningCollector:
    """Non-persisting Champion repository used only to collect selected plans."""

    def __init__(
        self,
        *,
        program: FrozenShadowProgram,
        cohort: ShadowCohort,
        parameter_hash: str,
        source_evaluations: Mapping[str, ShadowSourceEvaluation],
        universe_buckets: Mapping[str, str],
        universe_release_hash: str,
        market_calendar_hash: str,
        planning_policy_hash: str,
        commitments: ShadowPlanningCommitments,
    ) -> None:
        self._program = program
        self._cohort = cohort
        self._parameter_hash = parameter_hash
        self._source_evaluations = source_evaluations
        self._universe_buckets = universe_buckets
        self._universe_release_hash = universe_release_hash
        self._market_calendar_hash = market_calendar_hash
        self._planning_policy_hash = planning_policy_hash
        self._commitments = commitments
        self.sensor_bar_hashes: dict[str, tuple[str, ...]] = {}
        self.plans: list[ShadowPlan] = []
        self.evaluations: dict[str, ShadowEvaluation] = {}

    def has_processed_signal_session(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> bool:
        del signal_session, symbols
        return False

    def persist_sensor_data(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        recorded_at: datetime,
    ) -> bool:
        del sessions, provider_response, recorded_at
        normalized = symbol.strip().upper()
        if normalized not in SENSORS or normalized in self.sensor_bar_hashes:
            return False
        hashes = tuple(item.raw_content_hash for item in bars)
        if len(hashes) != 252:
            return False
        self.sensor_bar_hashes[normalized] = hashes
        return True

    def persist_outcome(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        evaluation: Evaluation,
        regime: Regime,
        evaluation_status: str,
        plan: PaperTradePlan | None,
        recorded_at: datetime,
    ) -> PersistedOutcome:
        signal_session = sessions[-1].session_date
        del provider_response, recorded_at
        source = self._source_evaluations[symbol]
        source_bar_hashes = tuple(item.raw_content_hash for item in bars)
        input_hash = _canonical_hash(
            {
                "schema_version": "prospective-shadow-input-v1",
                "program_hash": self._program.program_hash,
                "cohort": self._cohort.value,
                "parameter_hash": self._parameter_hash,
                "symbol": symbol,
                "signal_session": signal_session,
                "effective_regime": regime.value,
                "source_bar_hashes": source_bar_hashes,
                "universe_release_hash": self._universe_release_hash,
                "market_calendar_hash": self._market_calendar_hash,
            }
        )
        policy_evidence = PortfolioPolicyEvidence(
            symbol=symbol,
            bucket=self._universe_buckets[symbol],
            sessions=tuple(item.bar.session.isoformat() for item in bars),
            closes=tuple(item.bar.close for item in bars),
            bar_content_hashes=source_bar_hashes,
        )
        selection = evaluation.decision_snapshot.get("portfolio_selection")
        if selection is None and evaluation.candidate is None and plan is None:
            selection = {
                "selected": False,
                "selection_rank": None,
                "reason_codes": [],
                "pairwise_correlations": {},
            }
        if not isinstance(selection, dict):
            raise ValueError("Shadow evaluation lacks portfolio selection evidence.")
        selected = selection.get("selected") is True
        selection_rank = selection.get("selection_rank")
        reason_codes = selection.get("reason_codes")
        if (
            selected != (plan is not None)
            or (selected and (type(selection_rank) is not int or selection_rank <= 0))
            or (not selected and selection_rank is not None)
            or not isinstance(reason_codes, list)
            or any(not isinstance(value, str) or not value for value in reason_codes)
        ):
            raise ValueError("Shadow portfolio selection evidence is inconsistent.")
        decision_snapshot: dict[str, object] = {
            "schema_version": "prospective-shadow-evaluation-v1",
            "program_hash": self._program.program_hash,
            "cohort": self._cohort.value,
            "parameter_hash": self._parameter_hash,
            "symbol": symbol,
            "signal_session": signal_session.isoformat(),
            "status": evaluation_status,
            "effective_regime": regime.value,
            "input_hash": input_hash,
            "source_strategy_evaluation": {
                "id": str(source.evaluation_id),
                "decision_hash": source.decision_hash,
            },
            "source_bar_hashes": list(source_bar_hashes),
            "universe_release_hash": self._universe_release_hash,
            "market_calendar_hash": self._market_calendar_hash,
            "planning_policy_hash": self._planning_policy_hash,
            "evaluation": asdict(evaluation),
            "shadow_portfolio_selection": {
                "starting_ledger_hash": self._commitments.ledger_hash,
                "selected": selected,
                "selection_rank": selection_rank,
                "reason_codes": reason_codes,
                "pairwise_correlations": selection.get("pairwise_correlations", {}),
            },
        }
        decision_hash = _canonical_hash(decision_snapshot)
        evaluation_id = shadow_evaluation_id(
            program_id=self._program.id,
            cohort=self._cohort,
            instrument_id=source.instrument_id,
            signal_session=signal_session,
        )
        shadow_evaluation = ShadowEvaluation(
            id=evaluation_id,
            program_id=self._program.id,
            cohort=self._cohort,
            instrument_id=source.instrument_id,
            symbol=symbol,
            signal_session=signal_session,
            parameter_hash=self._parameter_hash,
            input_hash=input_hash,
            decision_hash=decision_hash,
            status=evaluation_status,
            decision_snapshot=decision_snapshot,
            source_bar_hashes=source_bar_hashes,
            universe_release_hash=self._universe_release_hash,
            market_calendar_hash=self._market_calendar_hash,
        )
        self.evaluations[symbol] = shadow_evaluation
        if plan is not None:
            assert isinstance(selection_rank, int)
            self.plans.append(
                ShadowPlan(
                    id=shadow_plan_id(
                        program_id=self._program.id,
                        cohort=self._cohort,
                        decision_hash=plan.decision_hash,
                    ),
                    program=self._program,
                    cohort=self._cohort,
                    parameter_hash=self._parameter_hash,
                    signal_session=signal_session,
                    selection_rank=selection_rank,
                    paper_plan=plan,
                    source_evaluation_id=evaluation_id,
                    source_evaluation_hash=decision_hash,
                    universe_release_hash=self._universe_release_hash,
                    market_calendar_hash=self._market_calendar_hash,
                    planning_policy_hash=self._planning_policy_hash,
                    portfolio_policy_evidence=policy_evidence,
                )
            )
        return PersistedOutcome(
            evaluation_id=evaluation_id,
            signal_id=None,
            trade_plan_id=None,
            created_evaluation=False,
            created_plan=False,
        )

    def persist_matured_shadow_outcomes(self, *, recorded_at: datetime) -> int:
        del recorded_at
        return 0


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(shadow_canonical_json(value).encode()).hexdigest()


class ShadowObservationRunner:
    """Collect ordered counterfactual evidence; never submit broker orders."""

    def __init__(
        self,
        *,
        repository: ShadowObservationRepository,
        contexts: ShadowPlanContextSource,
        quotes: ShadowBatchQuoteSource,
        intervals: ShadowIntervalSource | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repository = repository
        self._contexts = contexts
        self._quotes = quotes
        self._intervals = intervals
        self._clock = clock
        self._valuation_offset = 0

    def run(self, *, now: datetime, worker: ShadowWorkerEvidence) -> ShadowObservationCycleResult:
        result = self._run_execution(now=now, worker=worker)
        # Missing valuation stays pending and blocks equity qualification without
        # changing the already-completed execution result.
        with suppress(SQLAlchemyError, ValueError):
            self._drain_valuations(now=_aware(self._clock(), "valuation query time"))
        return result

    def _drain_valuations(self, *, now: datetime) -> None:
        requests = self._repository.pending_valuation_requests(now=now)
        if not requests or self._intervals is None:
            return
        offset = self._valuation_offset % len(requests)
        requests = (*requests[offset:], *requests[:offset])
        groups: dict[datetime, list[ShadowValuationRequest]] = {}
        for request in requests[:MAX_SHADOW_PLANS_PER_CYCLE]:
            groups.setdefault(request.point_at, []).append(request)
        batches = 0
        for group in groups.values():
            for offset in range(0, len(group), MAX_SHADOW_SYMBOLS_PER_CYCLE):
                if batches >= 2:
                    return
                batches += 1
                batch = group[offset : offset + MAX_SHADOW_SYMBOLS_PER_CYCLE]
                self._valuation_offset += len(batch)
                try:
                    marks = self._intervals.valuation_marks(requests=batch, queried_at=now)
                except (AlpacaMarketDataError, ShadowIntervalEvidenceError, ValueError):
                    continue
                identities = {
                    (request.program_id, request.instrument_id, request.symbol, request.point_at)
                    for request in batch
                }
                for mark in marks:
                    if (
                        mark.program_id,
                        mark.instrument_id,
                        mark.symbol,
                        mark.point_at,
                    ) in identities:
                        self._repository.append_valuation_mark(mark)

    def _run_execution(
        self, *, now: datetime, worker: ShadowWorkerEvidence
    ) -> ShadowObservationCycleResult:
        started_at = _aware(now, "now")
        settlement_reasons, settled = self._drain_pending_settlements(now=started_at)
        reasons: list[str] = list(settlement_reasons)
        cursors = self._repository.pending_plan_cursors(now=started_at)
        if not cursors:
            return ShadowObservationCycleResult(
                status="COMPLETE" if settled else "IDLE",
                observed=settled,
            )
        if len(cursors) > MAX_SHADOW_PLANS_PER_CYCLE:
            return ShadowObservationCycleResult(
                status="FAILED_CLOSED",
                pending=len(cursors),
                failure_reasons=("SHADOW_PENDING_PLANS_EXCEED_CYCLE_LIMIT",),
            )
        contexts: dict[uuid.UUID, ShadowPlanCycleContext] = {}
        for cursor in cursors:
            plan = cursor.plan
            context = self._contexts.context_for_plan(plan=plan, now=started_at)
            if context is not None:
                contexts[plan.id] = context
        if not contexts:
            return ShadowObservationCycleResult(status="IDLE", pending=len(cursors))
        actionable = tuple(
            cursor
            for cursor in cursors
            if cursor.plan.id in contexts
            and (
                cursor.lifecycle.state is not ShadowPlanState.WAITING
                or contexts[cursor.plan.id].regular_window_started_at
                <= started_at
                <= contexts[cursor.plan.id].regular_window_ended_at
            )
        )
        if not actionable:
            return ShadowObservationCycleResult(status="IDLE", pending=len(cursors))
        unsettled_plan_ids = {
            pending.plan_id for pending in self._repository.pending_settlements(now=started_at)
        }
        waiting = tuple(
            cursor
            for cursor in actionable
            if cursor.lifecycle.state is ShadowPlanState.WAITING
            and cursor.plan.id not in unsettled_plan_ids
        )
        symbols = tuple(dict.fromkeys(cursor.plan.paper_plan.symbol for cursor in waiting))
        snapshots: dict[str, AlpacaActivationSnapshot] = {}
        batch_incomplete = False
        try:
            for offset in range(0, len(symbols), MAX_SHADOW_SYMBOLS_PER_CYCLE):
                batch = symbols[offset : offset + MAX_SHADOW_SYMBOLS_PER_CYCLE]
                try:
                    received = self._quotes.activation_snapshots(batch)
                except (AlpacaMarketDataError, ValueError):
                    received = {}
                if set(received) == set(batch):
                    snapshots.update(received)
                    continue
                batch_incomplete = True
                reasons.append("SHADOW_ACTIVATION_SNAPSHOT_INCOMPLETE")
                # Retry a bounded single-symbol request so one malformed
                # response cannot head-of-line block unrelated Shadow plans.
                for symbol in batch:
                    try:
                        single = self._quotes.activation_snapshots((symbol,))
                    except (AlpacaMarketDataError, ValueError):
                        continue
                    if set(single) == {symbol}:
                        snapshots[symbol] = single[symbol]
        except (AlpacaMarketDataError, ValueError):
            return ShadowObservationCycleResult(
                status="FAILED_CLOSED",
                pending=len(cursors),
                failure_reasons=("SHADOW_ACTIVATION_SNAPSHOT_INCOMPLETE",),
            )
        interval_evidence: dict[uuid.UUID, ShadowIntervalEvidence] = {}
        interval_incomplete = False
        for cursor in actionable:
            if cursor.lifecycle.state is ShadowPlanState.WAITING:
                continue
            if self._intervals is None:
                interval_incomplete = True
                reasons.append("SHADOW_INTERVAL_SOURCE_MISSING")
                continue
            try:
                if cursor.lifecycle.state in {
                    ShadowPlanState.OPEN,
                    ShadowPlanState.REDUCED,
                }:
                    evidence = self._intervals.realtime_evidence(
                        cursor=cursor,
                        context=contexts[cursor.plan.id],
                        observed_until=started_at,
                    )
                else:
                    evidence = self._intervals.interval_evidence(
                        cursor=cursor,
                        context=contexts[cursor.plan.id],
                        observed_until=started_at,
                    )
            except (AlpacaMarketDataError, ShadowIntervalEvidenceError, ValueError) as error:
                interval_incomplete = True
                reasons.append(shadow_interval_failure_reason(error))
                continue
            if evidence is None:
                interval_incomplete = True
                reasons.append("SHADOW_INTERVAL_EVIDENCE_EMPTY")
                continue
            cutoff_context = self._contexts.context_for_plan(
                plan=cursor.plan,
                now=evidence.cutoff_at,
            )
            original_context = contexts[cursor.plan.id]
            if (
                cutoff_context is None
                or cutoff_context.market_session != original_context.market_session
                or cutoff_context.regular_window_started_at
                != original_context.regular_window_started_at
                or cutoff_context.regular_window_ended_at
                != original_context.regular_window_ended_at
            ):
                interval_incomplete = True
                reasons.append("SHADOW_CUTOFF_CONTEXT_CHANGED")
                continue
            contexts[cursor.plan.id] = cutoff_context
            interval_evidence[cursor.plan.id] = evidence
        received_at = _aware(self._clock(), "shadow receive time")
        if not timedelta(0) <= received_at - started_at <= MAX_SHADOW_RECEIVE_DELAY:
            return ShadowObservationCycleResult(
                status="FAILED_CLOSED",
                pending=len(cursors),
                failure_reasons=shadow_failure_reasons(
                    [*reasons, "SHADOW_RECEIVE_DELAY_EXCEEDED"]
                ),
            )
        observed = 0
        for cursor in actionable:
            plan = cursor.plan
            context = contexts.get(plan.id)
            if context is None:
                continue
            if (
                cursor.lifecycle.state is ShadowPlanState.WAITING
                and plan.paper_plan.symbol not in snapshots
            ):
                continue
            if plan.id in unsettled_plan_ids:
                continue
            interval = interval_evidence.get(plan.id)
            if cursor.lifecycle.state is not ShadowPlanState.WAITING and interval is None:
                continue
            snapshot = snapshots[plan.paper_plan.symbol] if interval is None else interval.snapshot
            evidence_cutoff_at = received_at if interval is None else interval.cutoff_at
            try:
                activation = _activation_observation(
                    snapshot=snapshot,
                    received_at=received_at,
                    evidence_cutoff_at=evidence_cutoff_at,
                    regular_session_open=True,
                )
            except ValueError:
                continue
            checkpoint_hash = worker.checkpoint_hash
            if checkpoint_hash is None:
                continue
            gates = PaperExecutionGates(
                provider_connectivity_enabled=True,
                paper_order_submission_enabled=False,
                live_execution_enabled=False,
                data_eligible=context.data_eligible,
                event_eligible=context.event_eligible,
                research_eligible=context.research_eligible,
                # Shadow cohorts have independent synthetic cash/exposure.
                # The real Paper account is used only as a broker-health sensor.
                cash_eligible=context.cash_eligible,
                exposure_eligible=context.exposure_eligible,
                broker_policy_eligible=(
                    worker.account_complete
                    and worker.account_eligible
                    and worker.broker_policy_eligible
                ),
                reconciliation_clean=(
                    worker.reconciliation_complete
                    and worker.reconciliation_clear
                    and worker.bootstrap_clear
                ),
                kill_switch_engaged=worker.kill_switch_engaged,
            )
            # Positions freeze raw facts first; only entry evidence is complete
            # at capture time. Delayed position fields are supplied on settlement.
            entry_interval = (
                interval if cursor.lifecycle.state is ShadowPlanState.ENTRY_PENDING else None
            )
            facts = ShadowRawCycleFacts(
                market_session=context.market_session,
                regular_window_started_at=context.regular_window_started_at,
                regular_window_ended_at=context.regular_window_ended_at,
                evidence_cutoff_at=evidence_cutoff_at,
                received_at=received_at,
                activation=activation,
                gates=gates,
                worker_healthy=True,
                broker_healthy=(worker.account_complete and worker.account_eligible),
                reconciliation_healthy=(
                    worker.reconciliation_complete
                    and worker.reconciliation_clear
                    and worker.bootstrap_clear
                ),
                checkpoint_hash=checkpoint_hash,
                event_snapshot_current=context.event_snapshot_current,
                mandatory_event_exit_due=context.mandatory_event_exit_due,
                event_snapshot_source_at=context.event_snapshot_source_at,
                event_snapshot_hash=context.event_snapshot_hash,
                interval_started_at=(
                    entry_interval.started_at if entry_interval is not None else None
                ),
                interval_ended_at=(
                    entry_interval.cutoff_at if entry_interval is not None else None
                ),
                interval_low_trade=(
                    entry_interval.low_trade if entry_interval is not None else None
                ),
                interval_min_ask=(entry_interval.min_ask if entry_interval is not None else None),
                interval_min_ask_at=(
                    entry_interval.min_ask_at if entry_interval is not None else None
                ),
                interval_provider=(entry_interval.provider if entry_interval is not None else None),
                interval_feed=(entry_interval.feed if entry_interval is not None else None),
                interval_market_coverage=(
                    entry_interval.market_coverage if entry_interval is not None else None
                ),
                interval_page_hashes=(
                    entry_interval.page_hashes if entry_interval is not None else ()
                ),
                interval_event_hashes=(
                    entry_interval.event_hashes if entry_interval is not None else ()
                ),
                interval_event_count=(
                    entry_interval.event_count if entry_interval is not None else 0
                ),
                interval_evidence_hash=(
                    entry_interval.evidence_hash if entry_interval is not None else None
                ),
                interval_complete=entry_interval is not None,
            )
            if cursor.lifecycle.state in {
                ShadowPlanState.OPEN,
                ShadowPlanState.REDUCED,
            }:
                self._repository.capture_realtime_cycle(plan_id=plan.id, facts=facts)
            else:
                self._repository.append_cycle_facts(plan_id=plan.id, facts=facts)
            observed += 1
        failed = bool(
            batch_incomplete or interval_incomplete or settlement_reasons or not observed
        )
        if not observed:
            reasons.append("SHADOW_NO_OBSERVATION")
        return ShadowObservationCycleResult(
            status="FAILED_CLOSED" if failed else "COMPLETE",
            observed=observed + settled,
            pending=len(cursors),
            failure_reasons=shadow_failure_reasons(reasons) if failed else (),
        )

    def _drain_pending_settlements(self, *, now: datetime) -> tuple[tuple[str, ...], int]:
        pending = self._repository.pending_settlements(now=now)
        if not pending:
            return (), 0
        if self._intervals is None:
            return ("SHADOW_INTERVAL_SOURCE_MISSING",), 0
        cursors = {
            cursor.plan.id: cursor for cursor in self._repository.pending_plan_cursors(now=now)
        }
        incomplete: list[str] = []
        settled = 0
        for raw in pending:
            cursor = cursors.get(raw.plan_id)
            if cursor is None:
                incomplete.append("SHADOW_SETTLEMENT_CURSOR_MISSING")
                continue
            facts = raw.facts
            # Cap the provider request at the immutable realtime cutoff.  The
            # settlement delay controls availability, never the interval end.
            context = ShadowPlanCycleContext(
                market_session=facts.market_session,
                regular_window_started_at=facts.regular_window_started_at,
                regular_window_ended_at=facts.evidence_cutoff_at,
                data_eligible=facts.gates.data_eligible,
                event_eligible=facts.gates.event_eligible,
                research_eligible=facts.gates.research_eligible,
                cash_eligible=facts.gates.cash_eligible,
                exposure_eligible=facts.gates.exposure_eligible,
                event_snapshot_current=facts.event_snapshot_current,
                mandatory_event_exit_due=facts.mandatory_event_exit_due,
                event_snapshot_source_at=facts.event_snapshot_source_at,
                event_snapshot_hash=facts.event_snapshot_hash,
            )
            try:
                evidence = self._intervals.interval_evidence(
                    cursor=cursor,
                    context=context,
                    observed_until=now,
                )
            except (AlpacaMarketDataError, ShadowIntervalEvidenceError, ValueError) as error:
                incomplete.append(shadow_interval_failure_reason(error))
                continue
            if (
                evidence is None
                or evidence.cutoff_at != facts.evidence_cutoff_at
                or evidence.market_coverage != "CONSOLIDATED_MINUTE"
            ):
                incomplete.append("SHADOW_SETTLEMENT_EVIDENCE_INCOMPLETE")
                continue
            self._repository.finalize_cycle(
                raw_cycle_id=raw.id,
                settlement=ShadowIntervalSettlementFacts(
                    settled_at=now,
                    interval_started_at=evidence.started_at,
                    interval_ended_at=evidence.cutoff_at,
                    interval_low_trade=evidence.low_trade,
                    interval_min_ask=evidence.min_ask,
                    interval_min_ask_at=evidence.min_ask_at,
                    interval_provider=evidence.provider,
                    interval_feed=evidence.feed,
                    interval_market_coverage=evidence.market_coverage,
                    interval_page_hashes=evidence.page_hashes,
                    interval_event_hashes=evidence.event_hashes,
                    interval_event_count=evidence.event_count,
                    interval_evidence_hash=evidence.evidence_hash,
                ),
            )
            settled += 1
        return shadow_failure_reasons(incomplete), settled


def _activation_observation(
    *,
    snapshot: AlpacaActivationSnapshot,
    received_at: datetime,
    evidence_cutoff_at: datetime,
    regular_session_open: bool,
) -> ActivationObservation:
    if (
        snapshot.quote_at > evidence_cutoff_at
        or snapshot.trade_at > evidence_cutoff_at
        or evidence_cutoff_at - snapshot.quote_at > MAX_SHADOW_PROVIDER_AGE
        or evidence_cutoff_at - snapshot.trade_at > MAX_SHADOW_PROVIDER_AGE
    ):
        raise ValueError("Shadow provider snapshot is stale or from the future.")
    return ActivationObservation(
        source="ALPACA_MARKET_DATA",
        symbol=snapshot.symbol,
        feed=snapshot.feed,
        observed_at=evidence_cutoff_at,
        last_trade=snapshot.last_trade,
        bid=snapshot.bid,
        ask=snapshot.ask,
        last_trade_at=snapshot.trade_at,
        quote_at=snapshot.quote_at,
        regular_session_open=regular_session_open,
        quote_conditions=snapshot.quote_conditions,
        trade_conditions=snapshot.trade_conditions,
    )


class ShadowAssessmentRunner:
    def __init__(self, repository: ShadowRepository) -> None:
        self._repository = repository

    def run(self, *, now: datetime) -> ShadowPromotionAssessment | None:
        current = _aware(now, "now")
        program = self._repository.active_program()
        if program is None:
            return None
        assessment_input = self._repository.assessment_input(program_id=program.id, now=current)
        if assessment_input is None:
            return None
        outcomes, context = assessment_input
        assessment = assess_shadow_promotion(
            program=program,
            outcomes=outcomes,
            context=context,
            now=current,
        )
        self._repository.persist_assessment(assessment)
        return assessment


@dataclass(frozen=True, slots=True)
class ShadowGovernanceCycleResult:
    status: str
    nominated: bool = False
    expired_plans: int = 0
    assessed: bool = False
    nomination_skipped_reason: str | None = None
    # Set only with status FAILED_CLOSED: a stable reason code, never a message.
    failure_reason: str | None = None
    # Generation reads appended this cycle (descriptive or the terminal read).
    generation_reads: int = 0
    # True when a generation was admitted from its manifest this cycle.
    generation_admitted: bool = False


class GenerationReadSource(Protocol):
    def run(self, *, now: datetime) -> int: ...


@dataclass(frozen=True, slots=True)
class GenerationAdmissionResult:
    # True only when this call wrote a new generation (an identical retry is False).
    admitted: bool = False
    # Stable reason code when the registration was refused; nothing was written.
    refused_reason: str | None = None


class GenerationAdmissionSource(Protocol):
    def admit(self, *, now: datetime) -> GenerationAdmissionResult: ...


class GenerationRegistrar(Protocol):
    def generation_registered(self, registration: GenerationRegistration) -> bool: ...

    def register_generation(
        self, registration: GenerationRegistration, *, now: datetime
    ) -> GenerationManifest: ...


class ManifestGenerationAdmission:
    """Admit a generation only from its registered manifest (N-02; W-11 supplies it).

    ``registration`` returns the frozen registration (the W-11 document's
    parameters, calendar and hashes) or None when nothing is registered. The
    repository builds and verifies the manifest, refuses a duplicate or a
    non-prospective start, and is idempotent for an identical retry.
    """

    def __init__(
        self,
        repository: GenerationRegistrar,
        registration: Callable[[], GenerationRegistration | None],
    ) -> None:
        self._repository = repository
        self._registration = registration

    def admit(self, *, now: datetime) -> GenerationAdmissionResult:
        registration = self._registration()
        if registration is None:
            return GenerationAdmissionResult()
        existed = self._repository.generation_registered(registration)
        try:
            self._repository.register_generation(registration, now=now)
        except GenerationAdmissionRefused as refused:
            return GenerationAdmissionResult(refused_reason=refused.reason_code)
        return GenerationAdmissionResult(admitted=not existed)


class ShadowGovernanceRunner:
    """Drive Shadow admission, expiry, assessment and reads; never a broker boundary.

    Admission is only through a generation manifest (W-05; ledger N-01/N-02):
    the 15-session legacy nomination path no longer freezes new programs unless
    ``legacy_nomination`` is set explicitly. A legacy program that is already
    frozen keeps its v1 semantics and is still expired and assessed here. An
    open generation is read only at its fixed descriptive and terminal sessions.
    """

    def __init__(
        self,
        repository: ShadowRepository,
        *,
        generation_reads: GenerationReadSource | None = None,
        generation_admission: GenerationAdmissionSource | None = None,
        legacy_nomination: bool = False,
    ) -> None:
        self._repository = repository
        self._assessment = ShadowAssessmentRunner(repository)
        self._generation_reads = generation_reads
        self._generation_admission = generation_admission
        self._legacy_nomination = legacy_nomination

    def run(self, *, now: datetime) -> ShadowGovernanceCycleResult:
        current = _aware(now, "now")
        skipped_reason: str | None = None
        nominated = False
        if self._legacy_nomination:
            try:
                nomination = self._repository.next_nomination(now=current)
            except ShadowNominationDeferred as deferred:
                # A data gap skips nomination this cycle; nothing is frozen or promoted.
                nomination = None
                skipped_reason = deferred.reason_code
            nominated = (
                nomination is not None
                and self._repository.nominate_program(nomination) is not None
            )
        admission = (
            GenerationAdmissionResult()
            if self._generation_admission is None
            else self._generation_admission.admit(now=current)
        )
        if admission.refused_reason is not None:
            skipped_reason = admission.refused_reason
        expired = self._repository.expire_waiting_plans(now=current)
        assessed = self._assessment.run(now=current) is not None
        reads = (
            0 if self._generation_reads is None else self._generation_reads.run(now=current)
        )
        return ShadowGovernanceCycleResult(
            status=(
                "COMPLETE"
                if nominated or admission.admitted or expired or assessed or reads
                else "IDLE"
            ),
            nominated=nominated or admission.admitted,
            expired_plans=expired,
            assessed=assessed,
            nomination_skipped_reason=skipped_reason,
            generation_reads=reads,
            generation_admitted=admission.admitted,
        )
