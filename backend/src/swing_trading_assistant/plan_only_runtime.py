"""Concrete, read-only Champion PLAN_ONLY worker runtime.

This module may read market data and persist immutable plans.  It never arms an
Alpaca client for order submission and deliberately has no Paper runtime.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from typing import Any, Protocol, cast

from sqlalchemy.exc import SQLAlchemyError

import swing_trading_assistant.evaluation_only as evaluation_only_module
from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.evaluation_only import (
    CUT_MODE_CONFLICT,
    CUT_MODE_EVALUATION_ONLY,
    CUT_MODE_PUBLICATION,
    SourceIdentity,
    evaluation_only_effective,
)
from swing_trading_assistant.event_context_repository import (
    EventContextPlanner,
    PostgresEventContextRepository,
)
from swing_trading_assistant.history_backfill import (
    HistoryBackfillConfig,
    HistoryBackfillResult,
    HistoryBackfillRunner,
    PostgresHistoryBackfillRepository,
)
from swing_trading_assistant.ingestion import (
    BarIngestionError,
    MarketSession,
    normalize_market_calendar,
)
from swing_trading_assistant.paper_universe import (
    CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS,
    PAPER_RESEARCH_UNIVERSE_SIZE,
    PaperResearchUniverse,
    UniverseOrigins,
    paper_universe_policy,
)
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence.evaluation_cut import (
    CutModeConflict,
    EvaluationOnlyState,
    ReleaseBindingRefused,
)
from swing_trading_assistant.persistence.split_reference import MAX_SECONDS_PER_LOOKUP
from swing_trading_assistant.plan_only_state import (
    CHAMPION_CONFLICT_AFTER_PUBLICATION,
    CHAMPION_OUTPUT_LATER_CONFLICT,
    CHAMPION_OUTPUT_VERIFIED,
    POST_PUBLICATION_STEP_FAILED,
    RELEASE_BINDING_REFUSED,
    SHADOW_PLANNING_FAILED_CLOSED,
    SHADOW_PLANNING_RETRY_PENDING,
    PlanOnlyRuntimeState,
)
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.providers import (
    MassiveClient,
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerProfileUnavailable,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.sector_classification import (
    SECTOR_ETFS,
    SectorClassification,
    SectorHoldingsFetch,
    SectorHoldingsFetchFailure,
    SpdrHoldingsClient,
    holdings_url,
)
from swing_trading_assistant.shadow_outcome_states import new_york_date
from swing_trading_assistant.signal_loss import SignalLossRollup
from swing_trading_assistant.strategy.activation import (
    EvaluationOnlyRelease,
    PaperStrategyAuthorityFrozen,
    PostgresPaperStrategyAuthority,
)
from swing_trading_assistant.strategy.cancellation_study_runtime import CancellationStudyPlanner
from swing_trading_assistant.strategy.release import StrategyRelease
from swing_trading_assistant.universe_discovery import (
    DISCOVERY_VERSION,
    UniverseDiscoverySummary,
    nominate_from_full_market_snapshot,
)
from swing_trading_assistant.universe_enrichment import (
    ASSESSMENT_VERSION,
    UniverseEnrichmentWorkItem,
    UniverseNominationAssessment,
    UniverseNominationProfileUnavailable,
    assess_nomination_profile_and_history,
    unavailable_nomination_profile,
)
from swing_trading_assistant.worker import (
    PaperWorkerRuntime,
    PlanOnlyCycleResult,
    PlanOnlyRunner,
)
from swing_trading_assistant.workflows.champion_daily import (
    ChampionDailyWorkflow,
    ChampionRepository,
    ChampionRunSummary,
    DailyBarsSource,
    HoldingsPolicyGate,
)

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}\Z")
_UNIVERSE_VERSION = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_MAX_CORE_UNIVERSE = 80
_MIN_MANIFEST_CORE_UNIVERSE = 50
_HISTORY_SESSION_COUNT = 252
_CALENDAR_LOOKBACK = timedelta(days=500)
# Covers the 30-session future calendar a Shadow nomination freezes (>= 25 required),
# with margin for holidays: 60 calendar days hold at least ~38 sessions.
_CALENDAR_LOOKAHEAD = timedelta(days=60)
_LOGGER = logging.getLogger(__name__)
_BAR_CLOSE_DELAY = timedelta(minutes=20)
# Idle probe after a success (post-publication steps, health). W-19: it never
# delays the next cut; that wake-up is the next session's close + _BAR_CLOSE_DELAY.
_SUCCESS_PROBE_INTERVAL = timedelta(hours=4)
_FAILURE_RETRY_INTERVAL = timedelta(minutes=15)
# W-19: probe used when the next session's close is unknown (never 4 hours).
_NEXT_CUT_UNKNOWN_PROBE_INTERVAL = timedelta(minutes=15)
NEXT_CUT_CALENDAR_UNKNOWN = "PLAN_ONLY_NEXT_CUT_CALENDAR_UNKNOWN"
_PROGRESS_INTERVAL = timedelta(minutes=1)
# While the strategy is frozen, release-independent upkeep (daily bars, signal
# loss) runs at most this often; the 30-second loop in between only reports.
_FROZEN_UPKEEP_INTERVAL = timedelta(minutes=15)
# A failed post-publication step is retried on the shorter failure cadence at
# most this many times per signal session; the session stays processed.
_POST_PUBLICATION_RETRY_LIMIT = 4
_PUBLISHED_CHAMPION_OUTPUT = frozenset({CHAMPION_OUTPUT_VERIFIED, CHAMPION_OUTPUT_LATER_CONFLICT})
# Shadow planning for one signal session: at most this many attempts, and only
# before the first activation session opens (the plans' entry window and an
# unchanged cohort ledger); later sessions are never back-filled.
_SHADOW_PLANNING_MAX_ATTEMPTS = 3


@dataclass(slots=True)
class _ShadowSessionState:
    """Process-local Shadow planning progress for one release and signal session."""

    key: tuple[object, ...]
    inputs: Mapping[str, Any]
    deadline: datetime
    champion_conflict: bool
    attempts: int = 0
    outcome: str = "PENDING"  # PENDING | COMPLETE | FAILED_CLOSED
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChampionPlanOnlyInputs:
    symbols: tuple[str, ...]
    portfolio: PortfolioSnapshot
    universe_version: str = "environment-legacy"
    universe_buckets: tuple[tuple[str, str], ...] = ()


class ProcessLocalPlanOnlyCadence:
    """Bound provider work while retaining the durable task-failure latch."""

    def __init__(
        self,
        *,
        success_probe_interval: timedelta = _SUCCESS_PROBE_INTERVAL,
        failure_retry_interval: timedelta = _FAILURE_RETRY_INTERVAL,
    ) -> None:
        if success_probe_interval <= timedelta(0) or failure_retry_interval <= timedelta(0):
            raise ValueError("PLAN_ONLY cadence intervals must be positive.")
        self._success_probe_interval = success_probe_interval
        self._failure_retry_interval = failure_retry_interval
        self._lock = Lock()
        self._not_before: datetime | None = None
        self._last_outcome: str | None = None
        self._successful_signal_session: date | None = None
        self._release: StrategyRelease | None = None
        self._nomination_coverage_complete = True
        self._last_failure_at: datetime | None = None
        self._degraded_reasons: tuple[str, ...] = ()
        self._post_publication_key: tuple[str, str, str, date] | None = None
        self._post_publication_retries = 0
        self._shadow_session: _ShadowSessionState | None = None
        # Strategy-frozen upkeep is release-independent, so it is not release-scoped.
        self._frozen_not_before: datetime | None = None
        self._frozen_failed = False

    def restore(self, state: PlanOnlyRuntimeState | None, *, release: StrategyRelease) -> None:
        if state is None:
            return
        with self._lock:
            # A persisted success is not a fresh retry after a crash/write failure.
            # Cold processes verify durable output before using the idle shortcut.
            if state.outcome == "SUCCESS" and (
                self._release != release or self._last_outcome != "SUCCESS"
            ):
                return
            if (self._release == release and self._last_failure_at is not None
                    and state.updated_at <= self._last_failure_at and state.outcome != "FAILURE"):
                return
            # Degraded post-publication codes are process-local facts about this
            # process's own success; they survive only a re-read of that success.
            if state.outcome != "SUCCESS" or (
                self._successful_signal_session != state.signal_session
            ):
                self._degraded_reasons = ()
            self._release = release
            self._not_before = state.retry_after
            self._last_outcome = state.outcome
            self._successful_signal_session = (
                state.signal_session if state.outcome == "SUCCESS" else None
            )
            self._nomination_coverage_complete = state.nomination_coverage_complete

    def coverage_complete(self, *, release: StrategyRelease) -> bool:
        with self._lock:
            return self._release != release or self._nomination_coverage_complete

    def reserve_post_publication_retry(
        self, signal_session: date, *, release: StrategyRelease,
    ) -> bool:
        """Bound the shorter-cadence retries of failed post-publication steps."""
        key = (release.strategy_id, release.version, release.parameter_hash, signal_session)
        with self._lock:
            if self._post_publication_key != key:
                self._post_publication_key = key
                self._post_publication_retries = 0
            if self._post_publication_retries >= _POST_PUBLICATION_RETRY_LIMIT:
                return False
            self._post_publication_retries += 1
            return True

    def shadow_session(
        self, key: tuple[object, ...],
    ) -> _ShadowSessionState | None:
        with self._lock:
            state = self._shadow_session
            return state if state is not None and state.key == key else None

    def start_shadow_session(self, state: _ShadowSessionState) -> None:
        with self._lock:
            self._shadow_session = state

    def degraded_reasons(self, *, release: StrategyRelease) -> tuple[str, ...]:
        with self._lock:
            return self._degraded_reasons if self._release == release else ()

    def has_unresolved_failure(self, *, release: StrategyRelease) -> bool:
        with self._lock:
            return self._release == release and self._last_outcome == "FAILURE"

    def deferred(self, now: datetime, *, release: StrategyRelease) -> PlanOnlyCycleResult | None:
        with self._lock:
            if self._release != release:
                self._release = release
                self._not_before = None
                self._last_outcome = None
                self._successful_signal_session = None
                self._nomination_coverage_complete = True
                self._last_failure_at = None
                self._degraded_reasons = ()
            if self._not_before is not None and now < self._not_before:
                if self._last_outcome == "SUCCESS":
                    return PlanOnlyCycleResult(
                        already_processed=True,
                        nomination_coverage_complete=self._nomination_coverage_complete,
                        degraded_reason_codes=self._degraded_reasons,
                    )
                return PlanOnlyCycleResult(
                    retry_deferred=True, unresolved_failure=self._last_outcome == "FAILURE",
                )
            # Reserve the retry window before releasing the lock. This keeps two
            # accidental concurrent cycles from starting the same provider work.
            self._last_outcome = "FAILURE"
            self._not_before = now + self._failure_retry_interval
            return None

    def frozen_upkeep_deferred(self, now: datetime) -> PlanOnlyCycleResult | None:
        """Report-only frozen cycle until upkeep is due; else reserve the attempt."""
        with self._lock:
            if self._frozen_not_before is not None and now < self._frozen_not_before:
                return PlanOnlyCycleResult(
                    strategy_frozen=True, unresolved_failure=self._frozen_failed,
                )
            # Reserved as failed until it completes, like ``deferred`` above.
            self._frozen_not_before = now + _FROZEN_UPKEEP_INTERVAL
            self._frozen_failed = True
            return None

    def record_frozen_upkeep_success(self) -> None:
        with self._lock:
            self._frozen_failed = False

    def clear_frozen_upkeep(self) -> None:
        with self._lock:
            self._frozen_not_before = None
            self._frozen_failed = False

    def already_processed(self, signal_session: date, *, release: StrategyRelease) -> bool:
        with self._lock:
            return self._release == release and self._successful_signal_session == signal_session

    def record_success(
        self, signal_session: date, now: datetime, *, release: StrategyRelease,
        nomination_coverage_complete: bool = True,
        degraded_reason_codes: tuple[str, ...] = (),
        probe_interval: timedelta | None = None,
        retry_after: datetime | None = None,
    ) -> None:
        with self._lock:
            if self._release != release:
                return
            self._successful_signal_session = signal_session
            self._last_outcome = "SUCCESS"
            # ``retry_after`` (W-19) is the exact durable wake-up, capped at the next
            # cut; the interval form is kept for callers without a calendar.
            self._not_before = retry_after if retry_after is not None else now + (
                self._success_probe_interval if probe_interval is None else probe_interval
            )
            self._nomination_coverage_complete = nomination_coverage_complete
            self._last_failure_at = None
            self._degraded_reasons = degraded_reason_codes

    def record_failure(self, now: datetime, *, release: StrategyRelease) -> None:
        with self._lock:
            if self._release != release:
                return
            self._last_outcome = "FAILURE"
            self._last_failure_at = now
            self._successful_signal_session = None
            self._not_before = now + self._failure_retry_interval
            self._degraded_reasons = ()


class ClosableDailyBarsSource(Protocol):
    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse: ...

    def close(self) -> None: ...

    def full_market_snapshot(self) -> MassiveFullMarketSnapshotResponse: ...

    def ticker_reference_response(
        self, symbol: str, *, as_of: date
    ) -> MassiveTickerReferenceResponse: ...


class ReadOnlyCalendarSource(Protocol):
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]: ...

    def close(self) -> None: ...


class ChampionWorkflowRunner(Protocol):
    def run(
        self,
        *,
        symbols: tuple[str, ...],
        universe_version: str,
        universe_buckets: Mapping[str, str],
        history_sessions: tuple[MarketSession, ...],
        activation_sessions: tuple[MarketSession, MarketSession],
        portfolio: PortfolioSnapshot,
        now: datetime,
        held_symbols: frozenset[str] = ...,
        holdings_policy: HoldingsPolicyGate | None = ...,
        universe_sectors: Mapping[str, SectorClassification] | None = ...,
        publish: bool = ...,
    ) -> ChampionRunSummary: ...


class SectorHoldingsSource(Protocol):
    def fetch_all(self) -> SectorHoldingsFetch: ...

    def close(self) -> None: ...


class SectorHoldingsSourceBuilder(Protocol):
    def __call__(self) -> SectorHoldingsSource: ...


class MassiveClientBuilder(Protocol):
    def __call__(self, api_key: str, base_url: str) -> ClosableDailyBarsSource: ...


class AlpacaCalendarClientBuilder(Protocol):
    def __call__(
        self,
        key_id: str,
        secret: str,
        base_url: str,
        *,
        order_submission_enabled: bool,
    ) -> ReadOnlyCalendarSource: ...


class ChampionRepositoryBuilder(Protocol):
    def __call__(self, settings: Settings, *, release: StrategyRelease) -> PlanOnlyRepository: ...


class PlanOnlyRepository(ChampionRepository, HoldingsPolicyGate, Protocol):
    def get_plan_only_runtime_state(self) -> PlanOnlyRuntimeState | None: ...

    def active_champion_plan_symbols(self) -> frozenset[str]: ...

    def persist_plan_only_runtime_state(self, *, state: PlanOnlyRuntimeState) -> None: ...

    def persist_activation_calendar(
        self, *, sessions: tuple[MarketSession, MarketSession], recorded_at: datetime,
    ) -> None: ...

    def has_processed_discovery(self, *, signal_session: date, discovery_version: str) -> bool: ...

    def persist_discovery(
        self,
        *,
        summary: UniverseDiscoverySummary,
        provider_response: MassiveFullMarketSnapshotResponse,
        recorded_at: datetime,
    ) -> bool: ...

    def pending_universe_enrichments(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
        limit: int,
    ) -> tuple[UniverseEnrichmentWorkItem, ...]: ...

    def count_pending_universe_enrichments(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
    ) -> int: ...

    def persist_universe_assessment(
        self,
        *,
        assessment: UniverseNominationAssessment,
        profile_response: MassiveTickerReferenceResponse,
        bars_response: MassiveDailyBarsResponse,
        history_sessions: tuple[MarketSession, ...],
        recorded_at: datetime,
    ) -> bool: ...

    def persist_universe_unavailability(
        self, *, disposition: UniverseNominationProfileUnavailable, recorded_at: datetime,
    ) -> bool: ...

    def resolve_paper_research_universe(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
        base_universe_version: str,
        core_symbols: tuple[str, ...],
        core_buckets: tuple[tuple[str, str], ...],
        recorded_at: datetime,
    ) -> PaperResearchUniverse: ...


class ChampionWorkflowBuilder(Protocol):
    def __call__(
        self,
        source: DailyBarsSource,
        repository: ChampionRepository,
        *,
        release: StrategyRelease,
    ) -> ChampionWorkflowRunner: ...


class PaperStrategyAuthority(Protocol):
    def active_release(self) -> StrategyRelease: ...


class PaperStrategyAuthorityBuilder(Protocol):
    def __call__(self, settings: Settings) -> PaperStrategyAuthority: ...


class PaperRuntimeFactory(Protocol):
    def create_paper(
        self, settings: Settings, *, order_submission_enabled: bool
    ) -> PaperWorkerRuntime: ...


class ShadowCloseCoordinator(Protocol):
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
    ) -> object: ...


class SignalLossRollupRunner(Protocol):
    """W-17 post-cut rollup (signal_loss.SignalLossRollup)."""

    def run(self, *, signal_session: date, now: datetime) -> int: ...


class ShadowCloseCoordinatorBuilder(Protocol):
    def __call__(self, settings: Settings) -> ShadowCloseCoordinator: ...


def parse_plan_only_inputs(env: Mapping[str, str]) -> ChampionPlanOnlyInputs:
    """Parse reviewed universe and capital facts without permissive defaults."""
    manifest_path = env.get("CORE_UNIVERSE_MANIFEST", "").strip()
    raw_symbols = env.get("CORE_UNIVERSE_SYMBOLS", "").strip()
    if manifest_path:
        if raw_symbols:
            raise ConfigurationError(
                "Configure either CORE_UNIVERSE_MANIFEST or CORE_UNIVERSE_SYMBOLS, not both."
            )
        symbols, universe_version, universe_buckets = _load_universe_manifest(Path(manifest_path))
        kept = tuple(symbol for symbol in symbols if symbol in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS)
        if kept:
            # The reviewed manifest keeps its size and universe-release identity
            # (54 core members, trials/Shadow evidence); the Champion workflow
            # rejects these members at admission, so they are never candidates.
            _LOGGER.warning(
                "CORE_UNIVERSE_MANIFEST lists benchmark/sensor symbols %s; they stay "
                "universe members but are never Champion candidates.",
                ",".join(kept),
            )
    else:
        if not raw_symbols:
            raise ConfigurationError(
                "CORE_UNIVERSE_MANIFEST or CORE_UNIVERSE_SYMBOLS is required for PLAN_ONLY mode."
            )
        symbols = tuple(part.strip().upper() for part in raw_symbols.split(","))
        stripped = tuple(
            symbol for symbol in symbols if symbol in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS
        )
        if stripped:
            # Benchmarks and regime sensors are never Champion candidates; the
            # workflow fetches the sensors itself, so the legacy list drops them.
            _LOGGER.warning(
                "CORE_UNIVERSE_SYMBOLS lists benchmark/sensor symbols %s; removed from "
                "the Champion universe (never candidates).",
                ",".join(stripped),
            )
            symbols = tuple(
                symbol for symbol in symbols if symbol not in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS
            )
        universe_version = "environment-legacy"
        universe_buckets = tuple((symbol, "legacy_unclassified") for symbol in symbols)
    if (
        not symbols
        or any(not symbol or _SYMBOL.fullmatch(symbol) is None for symbol in symbols)
        or len(symbols) != len(set(symbols))
        or len(symbols) > _MAX_CORE_UNIVERSE
    ):
        raise ConfigurationError(
            "CORE_UNIVERSE_SYMBOLS must contain 1-80 unique valid equity symbols."
        )
    portfolio = PortfolioSnapshot(
        equity=_required_positive_decimal(env, "CHAMPION_PAPER_EQUITY"),
        settled_unreserved_cash=_required_positive_decimal(env, "CHAMPION_PAPER_SETTLED_CASH"),
    )
    return ChampionPlanOnlyInputs(
        symbols=symbols,
        portfolio=portfolio,
        universe_version=universe_version,
        universe_buckets=universe_buckets,
    )


class ChampionPlanOnlyRunner:
    """One-shot provider runner whose clients are closed after every cycle."""

    def __init__(
        self,
        *,
        settings: Settings,
        inputs: ChampionPlanOnlyInputs,
        massive_builder: MassiveClientBuilder,
        alpaca_builder: AlpacaCalendarClientBuilder,
        repository_builder: ChampionRepositoryBuilder,
        workflow_builder: ChampionWorkflowBuilder,
        authority: PaperStrategyAuthority,
        cadence: ProcessLocalPlanOnlyCadence,
        shadow_coordinator: ShadowCloseCoordinator | None = None,
        cancellation_study: CancellationStudyPlanner | None = None,
        event_context: EventContextPlanner | None = None,
        history_backfill: HistoryBackfillRunner | None = None,
        sector_holdings_builder: SectorHoldingsSourceBuilder | None = None,
        signal_loss_rollup: SignalLossRollupRunner | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._clock = clock
        self._history_backfill = history_backfill
        self._signal_loss_rollup = signal_loss_rollup
        self._sector_holdings_builder = sector_holdings_builder
        self._settings = settings
        self._inputs = inputs
        self._massive_builder = massive_builder
        self._alpaca_builder = alpaca_builder
        self._repository_builder = repository_builder
        self._workflow_builder = workflow_builder
        self._authority = authority
        self._cadence = cadence
        self._shadow_coordinator = shadow_coordinator
        self._cancellation_study = cancellation_study
        self._event_context = event_context
        self._study_calendar_failed = False

    def run_cycle(self, *, now: datetime) -> PlanOnlyCycleResult:
        _require_plan_only_settings(self._settings)
        _require_aware(now)
        # Resolve authority before cadence shortcuts. A FROZEN event must stop
        # planning immediately even when the signal session was already processed.
        try:
            release = self._authority.active_release()
        except PaperStrategyAuthorityFrozen:
            # A governor freeze stops NEW plans only; it is not a planner failure
            # (the governor reports the same state as DEFERRED). Any other block,
            # such as a research-only exit policy, still fails closed.
            return self._run_frozen_cycle(now)
        self._cadence.clear_frozen_upkeep()
        repository = self._repository_builder(self._settings, release=release)
        try:
            durable_state = repository.get_plan_only_runtime_state()
        except Exception:
            self._cadence.record_failure(now, release=release)
            raise
        if durable_state is not None and now < durable_state.updated_at:
            return PlanOnlyCycleResult(retry_deferred=True, unresolved_failure=True)
        self._cadence.restore(durable_state, release=release)
        unresolved_failure = self._cadence.has_unresolved_failure(release=release)
        deferred = self._cadence.deferred(now, release=release)
        if deferred is not None:
            return deferred
        # Reserve before provider I/O: a crash must not erase an unresolved task.
        try:
            repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
                outcome="FAILURE", updated_at=now, retry_after=now + _FAILURE_RETRY_INTERVAL,
            ))
        except Exception:
            self._cadence.record_failure(now, release=release)
            raise
        assert self._settings.massive_api_key
        assert self._settings.alpaca_paper_api_key
        assert self._settings.alpaca_paper_api_secret

        massive: ClosableDailyBarsSource | None = None
        alpaca: ReadOnlyCalendarSource | None = None
        try:
            alpaca = self._alpaca_builder(
                self._settings.alpaca_paper_api_key,
                self._settings.alpaca_paper_api_secret,
                self._settings.alpaca_trading_base_url,
                order_submission_enabled=False,
            )
            history, activation = _calendar_windows(
                alpaca, now,
                persist_coverage=getattr(repository, "persist_calendar_coverage", None),
                persist_future=getattr(repository, "persist_future_calendar", None),
                study_calendar=(
                    None if self._cancellation_study is None else
                    lambda sessions: self._capture_study_calendar(sessions, now, release)
                ),
            )
            signal_session = history[-1].session_date
            # Daily-bar persistence stores history only. Publish the two actual
            # provider activation sessions before every durable/cached completion
            # exit, so a cold retry can repair previously missing calendar evidence.
            repository.persist_activation_calendar(sessions=activation, recorded_at=now)
            # W-47 Part B (Q11; 19.9.2): one authoritative cut per full source identity
            # and session across both modes, reserved before any cut work.
            cut_marker = None
            if evaluation_only_effective(signal_session):
                reserve = getattr(repository, "reserve_evaluation_cut", None)
                if reserve is not None:
                    try:
                        cut_marker = reserve(
                            signal_session=signal_session, mode=CUT_MODE_PUBLICATION,
                            activation_event_id=None, reserved_at=now,
                        )
                    except CutModeConflict:
                        return self._publication_mode_conflict(
                            repository, alpaca, release=release,
                            signal_session=signal_session, now=now, activation=activation,
                        )
            # Idempotent and retried on every non-deferred cycle; a failure is
            # post-publication degradation, never a Champion planner failure.
            post_step_failed = (
                not self._enroll_study_session(signal_session, now, release)
                or self._study_calendar_failed
            )
            discovery_processed = (
                not self._settings.universe_discovery_enabled
                or repository.has_processed_discovery(
                    signal_session=signal_session,
                    discovery_version=DISCOVERY_VERSION,
                )
            )
            enrichment_pending = 0
            if discovery_processed and self._settings.universe_discovery_enabled:
                enrichment_pending = repository.count_pending_universe_enrichments(
                    signal_session=signal_session,
                    discovery_version=DISCOVERY_VERSION,
                    assessment_version=ASSESSMENT_VERSION,
                )
            if not unresolved_failure and self._cadence.already_processed(
                signal_session, release=release,
            ):
                coverage_complete = self._cadence.coverage_complete(release=release)
                champion_conflict = CHAMPION_CONFLICT_AFTER_PUBLICATION in (
                    self._cadence.degraded_reasons(release=release)
                )
                # Bounded Shadow-only retry for this session; never Champion.
                shadow_code, shadow_pending = self._plan_shadow(
                    repository, release=release, signal_session=signal_session, now=now,
                    inputs=None, source=None, champion_conflict=champion_conflict,
                )
                degraded = _degraded_codes(
                    champion_conflict=champion_conflict, post_step_failed=post_step_failed,
                    shadow_code=shadow_code,
                    release_refused=RELEASE_BINDING_REFUSED in (
                        self._cadence.degraded_reasons(release=release)
                    ),
                )
                self._record_processed(
                    repository, release=release, signal_session=signal_session, now=now,
                    coverage_complete=coverage_complete, degraded=degraded,
                    retry_post_publication=post_step_failed or shadow_pending,
                    next_session=activation[0],
                )
                self._collect_event_context(signal_session, release)
                self._refresh_then_mature(
                    repository, alpaca, None, now, signal_session=signal_session,
                    pass_kind="UPKEEP",
                )
                self._run_signal_loss_rollup(signal_session, now)
                return PlanOnlyCycleResult(
                    already_processed=True, nomination_coverage_complete=coverage_complete,
                    degraded_reason_codes=degraded,
                )

            if not self._settings.universe_discovery_enabled:
                core_processed = repository.has_processed_signal_session(
                    signal_session=signal_session,
                    symbols=self._inputs.symbols,
                )
                if core_processed and not unresolved_failure:
                    degraded = _degraded_codes(
                        champion_conflict=False, post_step_failed=post_step_failed,
                        shadow_code=None,
                    )
                    self._record_processed(
                        repository, release=release, signal_session=signal_session, now=now,
                        coverage_complete=True, degraded=degraded,
                        retry_post_publication=post_step_failed,
                        next_session=activation[0],
                    )
                    self._collect_event_context(signal_session, release)
                    self._refresh_then_mature(
                        repository, alpaca, None, now, signal_session=signal_session,
                        pass_kind="UPKEEP",
                    )
                    self._run_signal_loss_rollup(signal_session, now)
                    return PlanOnlyCycleResult(
                        already_processed=True, degraded_reason_codes=degraded,
                    )
            massive = self._massive_builder(
                self._settings.massive_api_key, self._settings.massive_base_url
            )
            evaluated = published = 0
            # W-34: the session's universe policy sets the nomination list
            # length and the assessment batch (legacy sessions: 100 and 10).
            universe_policy = paper_universe_policy(signal_session)
            (
                discovery_source_count, discovery_nominated, discovery_assessed,
                enrichment_pending,
            ) = self._run_discovery(
                repository, massive, signal_session=signal_session, history=history,
                now=now, discovery_processed=discovery_processed,
                universe_policy=universe_policy, record_cut=True,
            )
            if enrichment_pending:
                unresolved = unresolved_failure
                progress_state = PlanOnlyRuntimeState(
                    outcome="FAILURE" if unresolved else "PROGRESS", updated_at=now,
                    retry_after=now + _PROGRESS_INTERVAL,
                )
                repository.persist_plan_only_runtime_state(state=progress_state)
                self._cadence.restore(progress_state, release=release)
                return PlanOnlyCycleResult(
                    unresolved_failure=unresolved,
                    submission_attempted=False,
                    discovery_source_count=discovery_source_count,
                    discovery_nominated=discovery_nominated,
                    discovery_assessed=discovery_assessed,
                    discovery_pending=enrichment_pending,
                )

            universe_release_hash: str | None = None
            universe_origins: UniverseOrigins | None = None
            if self._settings.universe_discovery_enabled:
                try:
                    universe = repository.resolve_paper_research_universe(
                        signal_session=signal_session,
                        discovery_version=DISCOVERY_VERSION,
                        assessment_version=ASSESSMENT_VERSION,
                        base_universe_version=self._inputs.universe_version,
                        core_symbols=self._inputs.symbols,
                        core_buckets=self._inputs.universe_buckets,
                        recorded_at=now,
                        # Part B only, so earlier repository fakes stay valid.
                        **({} if cut_marker is None else {"binding_marker": cut_marker}),
                    )
                except ReleaseBindingRefused as refusal:
                    return self._publication_release_refused(
                        repository, alpaca, release=release, signal_session=signal_session,
                        now=now, activation=activation, post_step_failed=post_step_failed,
                        refusal=refusal,
                    )
                target_symbols = universe.symbols
                target_buckets = dict(universe.buckets)
                universe_version = f"{universe.policy_version}:{universe.decision_hash[:12]}"
                universe_release_hash = universe.decision_hash
                # W-34: tiers of a wide release (None for a legacy release).
                universe_origins = universe.origins
            else:
                target_symbols = self._inputs.symbols
                target_buckets = dict(self._inputs.universe_buckets)
                universe_version = self._inputs.universe_version

            champion_status = _champion_output_status(
                repository, signal_session=signal_session, symbols=target_symbols,
            )
            if champion_status in _PUBLISHED_CHAMPION_OUTPUT:
                # Champion output for this session is durable and verified (or was,
                # before a later recompute met revised bars). Never recompute it:
                # the immutable evaluations would conflict with revised provider
                # bars and wedge the planner until the next signal-session cut.
                # Only post-publication steps run again below.
                unprocessed_symbols: tuple[str, ...] = ()
            else:
                unprocessed_symbols = tuple(
                    symbol
                    for symbol in target_symbols
                    if unresolved_failure or not repository.has_processed_signal_session(
                        signal_session=signal_session,
                        symbols=(symbol,),
                    )
                )
            if unprocessed_symbols:
                # Recompute the whole immutable daily population after a
                # partial crash. Ranking and portfolio selection are global;
                # selecting only the unprocessed suffix could publish a second
                # independent set of plans. Persistence remains idempotent for
                # outcomes already committed before the crash.
                self._record_cut_started(repository, signal_session, now)
                self._record_cut_work(repository, signal_session, now)
                source = _MemoizedDailyBarsSource(massive)
                workflow = self._workflow_builder(source, repository, release=release)
                universe_sectors = self._freeze_sector_classification(
                    repository,
                    signal_session=signal_session,
                    members=tuple(
                        (symbol, target_buckets[symbol]) for symbol in target_symbols
                    ),
                    now=now,
                )
                # Only passed when frozen, so legacy workflow fakes stay valid.
                sector_arguments: dict[str, Any] = (
                    {} if universe_sectors is None
                    else {"universe_sectors": universe_sectors}
                )
                if universe_origins is not None:
                    # Wide releases only, so legacy workflow fakes stay valid.
                    sector_arguments["universe_origins"] = universe_origins
                summary = workflow.run(
                    symbols=target_symbols,
                    universe_version=universe_version,
                    universe_buckets=target_buckets,
                    history_sessions=history,
                    activation_sessions=activation,
                    portfolio=self._inputs.portfolio,
                    now=now,
                    held_symbols=repository.active_champion_plan_symbols(),
                    # Same portfolio rules as the ENTRY claim, against ACTIVE
                    # holdings, frozen per session (no recompute conflicts).
                    holdings_policy=repository,
                    **sector_arguments,
                )
                self._record_sector_policy_delta(
                    repository, summary=summary, signal_session=signal_session, now=now,
                )
                _validate_champion_summary(
                    summary,
                    signal_session=signal_session,
                    expected_evaluations=len(target_symbols),
                )
                if summary.non_executable_plan_symbols:
                    # Recorded per plan as CHAMPION_PLAN_NOT_EXECUTABLE audit rows.
                    _LOGGER.warning(
                        "CHAMPION_PLAN_NOT_EXECUTABLE signal_session=%s symbols=%s; "
                        "instrument type is not executable by the Paper worker.",
                        signal_session.isoformat(),
                        ",".join(summary.non_executable_plan_symbols),
                    )
                if summary.excluded_candidate_symbols:
                    _LOGGER.info(
                        "CHAMPION_CANDIDATE_EXCLUDED signal_session=%s symbols=%s; "
                        "benchmark/sensor symbols rejected at admission, no plan.",
                        signal_session.isoformat(),
                        ",".join(summary.excluded_candidate_symbols),
                    )
                evaluated = summary.evaluated
                published = (
                    len(summary.published_plan_hashes)
                    if summary.published_plan_hashes
                    else int(summary.published_plan_hash is not None)
                )
            else:
                source = _MemoizedDailyBarsSource(massive)
            champion_conflict = champion_status == CHAMPION_OUTPUT_LATER_CONFLICT
            if champion_conflict:
                # Degraded, not FAILED: the published rows and plans stay exactly
                # as they are and the quarantine audit stays visible.
                _LOGGER.warning(
                    "CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION signal_session=%s; "
                    "published Champion output and plans unchanged, no recompute.",
                    signal_session.isoformat(),
                )
            elif champion_status != CHAMPION_OUTPUT_VERIFIED and not (
                repository.has_processed_signal_session(
                    signal_session=signal_session, symbols=target_symbols,
                )
            ):
                # An idempotent workflow may report a clean retry while historical
                # quarantine or missing evidence still makes its output unusable.
                raise RuntimeError("Planner durable output is incomplete or quarantined.")
            # Champion output is durable and verified from here on. Every later
            # step is post-publication: its failure is logged and reported as
            # degraded, and must never force a Champion recompute.
            if not post_step_failed:
                post_step_failed = not self._enroll_study_session(signal_session, now, release)
            self._collect_event_context(signal_session, release)
            # Research replay requires a full population. A smaller independently
            # complete operational selection is usable, not a planner failure.
            shadow_code = None
            shadow_pending = False
            # W-34: a wide release is a full population under its complete-
            # release rule (a short pool can qualify); a legacy one at 100.
            research_population = (
                universe.research_population_complete
                if universe_origins is not None
                else len(target_symbols) == PAPER_RESEARCH_UNIVERSE_SIZE and (
                    not self._settings.universe_discovery_enabled
                    or universe.nomination_coverage_complete
                )
            )
            if self._shadow_coordinator is not None and research_population:
                # Shadow is research-only: its failure fails closed for the Shadow
                # session and never turns completed Champion output into a planner
                # failure. A cycle that just computed Champion shares that exact
                # provider cut; any other cycle rebuilds the published cut.
                shadow_code, shadow_pending = self._plan_shadow(
                    repository, release=release, signal_session=signal_session, now=now,
                    inputs={
                        "symbols": target_symbols,
                        "universe_version": universe_version,
                        "universe_buckets": target_buckets,
                        "universe_release_hash": universe_release_hash,
                        "history_sessions": history,
                        "activation_sessions": activation,
                    },
                    source=source if unprocessed_symbols else None,
                    champion_conflict=champion_conflict,
                )
            coverage_complete = (
                universe.nomination_coverage_complete
                if self._settings.universe_discovery_enabled else True
            )
            degraded = _degraded_codes(
                champion_conflict=champion_conflict, post_step_failed=post_step_failed,
                shadow_code=shadow_code,
            )
            # The backfill commits before the session is recorded as processed;
            # it never raises, so the record below is unchanged by its outcome.
            self._refresh_then_mature(
                repository, alpaca, massive, now, signal_session=signal_session,
                pass_kind="CUT_SECOND_PASS" if unprocessed_symbols else "UPKEEP",
            )
            # A failed state write raises into the FAILURE path below; the next
            # cycle then finds the verified output and still does not recompute.
            self._record_processed(
                repository, release=release, signal_session=signal_session, now=now,
                coverage_complete=coverage_complete, degraded=degraded,
                retry_post_publication=post_step_failed or shadow_pending,
                next_session=activation[0],
            )
            if unprocessed_symbols:
                self._record_cut_finished(repository, signal_session, now)
            self._run_signal_loss_rollup(signal_session, now)
            return PlanOnlyCycleResult(
                nomination_coverage_complete=coverage_complete,
                evaluated=evaluated,
                published=published,
                submission_attempted=False,
                discovery_source_count=discovery_source_count,
                discovery_nominated=discovery_nominated,
                discovery_assessed=discovery_assessed,
                discovery_pending=enrichment_pending,
                degraded_reason_codes=degraded,
            )
        except Exception as error:
            if isinstance(error, BarIngestionError):
                # Every BarIngestionError message is fixed text plus ISO session
                # dates (ingestion/daily_bars.py): no provider values or secrets.
                _LOGGER.error("PLAN_ONLY_BAR_INGESTION_FAILED detail=%s", str(error)[:200])
            self._cadence.record_failure(now, release=release)
            repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
                outcome="FAILURE", updated_at=now, retry_after=now + _FAILURE_RETRY_INTERVAL,
            ))
            raise
        finally:
            try:
                if alpaca is not None:
                    alpaca.close()
            finally:
                try:
                    if massive is not None:
                        massive.close()
                finally:
                    try:
                        if self._cancellation_study is not None:
                            self._cancellation_study.close()
                    finally:
                        if self._event_context is not None:
                            self._event_context.close()

    def _run_discovery(
        self, repository: PlanOnlyRepository, massive: ClosableDailyBarsSource, *,
        signal_session: date, history: tuple[MarketSession, ...], now: datetime,
        discovery_processed: bool, universe_policy: Any, record_cut: bool,
    ) -> tuple[int, int, int, int]:
        """Discovery and one enrichment batch (shared by both cut modes).

        Returns (source count, nominated, assessed this cycle, still pending).
        ``record_cut`` (publication only) records the W-19 cut start.
        """
        discovery_source_count = discovery_nominated = 0
        if not discovery_processed:
            if record_cut:
                self._record_cut_started(repository, signal_session, now)
            provider_snapshot = massive.full_market_snapshot()
            discovery = nominate_from_full_market_snapshot(
                provider_snapshot,
                signal_session=signal_session,
                core_symbols=self._inputs.symbols,
                maximum_nominations=universe_policy.nomination_limit,
            )
            # Before the first durable write of this incomplete cut (20.8.2 item 1): a
            # crash right after discovery commits leaves the differing revision recorded.
            self._record_cut_work(repository, signal_session, now)
            if not repository.persist_discovery(
                summary=discovery,
                provider_response=provider_snapshot,
                recorded_at=now,
            ):
                raise RuntimeError("Universe discovery evidence conflicted.")
            discovery_source_count = discovery.source_count
            discovery_nominated = len(discovery.nominations)
        work_items = (
            repository.pending_universe_enrichments(
                signal_session=signal_session,
                discovery_version=DISCOVERY_VERSION,
                assessment_version=ASSESSMENT_VERSION,
                limit=universe_policy.enrichment_batch_size,
            )
            if self._settings.universe_discovery_enabled
            else ()
        )
        if discovery_processed and work_items:
            # Enrichment is work on a cut that is not yet complete (recorded above when
            # this cycle also ran discovery), and is recorded before its first write.
            self._record_cut_work(repository, signal_session, now)
        discovery_assessed = 0
        for work in work_items:
            try:
                profile_response = massive.ticker_reference_response(
                    work.symbol, as_of=signal_session
                )
            except MassiveTickerProfileUnavailable as error:
                disposition = unavailable_nomination_profile(work, evidence=error.evidence)
                if not repository.persist_universe_unavailability(
                    disposition=disposition, recorded_at=now,
                ):
                    raise RuntimeError("Universe unavailable evidence conflicted.") from None
                continue
            bars_response = massive.daily_bars_response(
                work.symbol,
                history[0].session_date,
                history[-1].session_date,
            )
            assessment = assess_nomination_profile_and_history(
                work,
                profile_response=profile_response,
                bars_response=bars_response,
                history_sessions=history,
                recorded_at=now,
            )
            if not repository.persist_universe_assessment(
                assessment=assessment,
                profile_response=profile_response,
                bars_response=bars_response,
                history_sessions=history,
                recorded_at=now,
            ):
                raise RuntimeError("Universe assessment evidence conflicted.")
            discovery_assessed += 1
        enrichment_pending = (
            repository.count_pending_universe_enrichments(
                signal_session=signal_session,
                discovery_version=DISCOVERY_VERSION,
                assessment_version=ASSESSMENT_VERSION,
            )
            if self._settings.universe_discovery_enabled
            else 0
        )
        return (
            discovery_source_count, discovery_nominated, discovery_assessed,
            enrichment_pending,
        )

    def _publication_mode_conflict(
        self, repository: PlanOnlyRepository, alpaca: ReadOnlyCalendarSource | None, *,
        release: StrategyRelease, signal_session: date, now: datetime,
        activation: tuple[MarketSession, MarketSession],
    ) -> PlanOnlyCycleResult:
        """The session's cut is reserved EVALUATION_ONLY (a resume inside a cut, Q11).

        Its evidence population stays the only one: nothing is evaluated, published or
        planned for it. The session is recorded processed so the next cut proceeds; the
        refresh and maturation still run.
        """
        _LOGGER.warning(
            "%s signal_session=%s mode=PUBLICATION; the evaluation-only population stands, "
            "no plan is published for this session.", CUT_MODE_CONFLICT,
            signal_session.isoformat(),
        )
        # A Shadow session already started for this session (by the evaluation-only cut)
        # keeps its bounded retry across the mode change (fix round 1, item 3).
        shadow_code, shadow_pending = self._plan_shadow(
            repository, release=release, signal_session=signal_session, now=now,
            inputs=None, source=None, champion_conflict=False,
        )
        degraded = _degraded_codes(
            champion_conflict=False, post_step_failed=False, shadow_code=shadow_code,
        )
        self._record_processed(
            repository, release=release, signal_session=signal_session, now=now,
            coverage_complete=True, degraded=degraded, retry_post_publication=shadow_pending,
            next_session=activation[0],
        )
        self._refresh_then_mature(
            repository, alpaca, None, now, signal_session=signal_session, pass_kind="UPKEEP",
        )
        self._run_signal_loss_rollup(signal_session, now)
        return PlanOnlyCycleResult(already_processed=True, degraded_reason_codes=degraded)

    def _publication_release_refused(
        self, repository: PlanOnlyRepository, alpaca: ReadOnlyCalendarSource | None, *,
        release: StrategyRelease, signal_session: date, now: datetime,
        activation: tuple[MarketSession, MarketSession], post_step_failed: bool,
        refusal: ReleaseBindingRefused,
    ) -> PlanOnlyCycleResult:
        """The session's stored release is not this publisher's (20.8.2 item 3).

        Nothing is evaluated, published or planned from it. The rows that decide this are
        immutable, so the session is recorded processed with its own reason code instead
        of failing every retry; the next cut proceeds, refresh and maturation still run.
        """
        _LOGGER.error(
            "%s signal_session=%s detail=%s nothing evaluated or published for this session.",
            RELEASE_BINDING_REFUSED, signal_session.isoformat(), str(refusal),
        )
        degraded = _degraded_codes(
            champion_conflict=False, post_step_failed=post_step_failed, shadow_code=None,
            release_refused=True,
        )
        self._record_processed(
            repository, release=release, signal_session=signal_session, now=now,
            coverage_complete=True, degraded=degraded,
            retry_post_publication=post_step_failed, next_session=activation[0],
        )
        self._refresh_then_mature(
            repository, alpaca, None, now, signal_session=signal_session, pass_kind="UPKEEP",
        )
        self._run_signal_loss_rollup(signal_session, now)
        return PlanOnlyCycleResult(already_processed=True, degraded_reason_codes=degraded)

    def _run_frozen_cycle(self, now: datetime) -> PlanOnlyCycleResult:
        """While FROZEN: the W-47 Part B evaluation cut from its switch, else upkeep only.

        Before ``EVALUATION_ONLY_EFFECTIVE_SESSION`` (New York date of ``now``) this is
        exactly today's upkeep-only frozen cycle. From it, when the latest row is FROZEN
        with a valid identity, the evaluation-only cut runs (B-2); an identity that
        cannot be read keeps the upkeep-only cycle and is logged.
        """
        if new_york_date(now) < evaluation_only_module.EVALUATION_ONLY_EFFECTIVE_SESSION:
            return self._run_frozen_upkeep(now)
        reader = getattr(self._authority, "evaluation_release", None)
        if reader is None:
            return self._run_frozen_upkeep(now)
        try:
            frozen = reader()
        except Exception as error:
            _LOGGER.error("EVALUATION_ONLY_IDENTITY_UNAVAILABLE error=%s; upkeep only.",
                          type(error).__name__)
            return self._run_frozen_upkeep(now)
        if frozen is None:
            return self._run_frozen_upkeep(now)
        return self._run_evaluation_cut(now, frozen)

    def _run_evaluation_cut(
        self, now: datetime, frozen: EvaluationOnlyRelease,
    ) -> PlanOnlyCycleResult:
        """W-47 Part B (B-2): the nonexecuting evaluation cut while FROZEN.

        Calendar, discovery, an evidence-only universe release, the Champion evaluation
        with ``publish=False`` through ``persist_evaluation_only``, Shadow planning under
        the unchanged identity, then the forward refresh and the second maturation pass.
        Never publishes, submits, claims, promotes or resumes; appends no activation row;
        never reads or writes the publication ``planner_runtime_state``. Its own durable
        cadence (close + 20 minutes, normal retries) is keyed by the five-field identity.
        """
        release = frozen.release
        repository: Any = self._repository_builder(self._settings, release=release)
        if not all(hasattr(repository, name) for name in (
            "get_evaluation_only_state", "persist_evaluation_only_state",
            "reserve_evaluation_cut", "resolve_evidence_research_universe",
            "persist_evaluation_only", "evaluation_only_output_status",
        )):
            return self._run_frozen_upkeep(now)
        cadence_identity = SourceIdentity.for_release(release, new_york_date(now))
        state = repository.get_evaluation_only_state(identity=cadence_identity)
        if state is not None and now < state.updated_at:
            return PlanOnlyCycleResult(strategy_frozen=True, unresolved_failure=True)
        if state is not None and now < state.retry_after:
            return PlanOnlyCycleResult(
                strategy_frozen=True, unresolved_failure=state.outcome == "FAILURE",
            )
        # Reserve before provider I/O: a crash must not erase an unresolved cut.
        repository.persist_evaluation_only_state(identity=cadence_identity, state=(
            EvaluationOnlyState("FAILURE", now, now + _FAILURE_RETRY_INTERVAL, None)
        ))
        assert self._settings.alpaca_paper_api_key
        assert self._settings.alpaca_paper_api_secret
        alpaca: ReadOnlyCalendarSource | None = None
        massive: ClosableDailyBarsSource | None = None
        try:
            alpaca = self._alpaca_builder(
                self._settings.alpaca_paper_api_key,
                self._settings.alpaca_paper_api_secret,
                self._settings.alpaca_trading_base_url,
                order_submission_enabled=False,
            )
            history, activation = _calendar_windows(
                alpaca, now,
                persist_coverage=getattr(repository, "persist_calendar_coverage", None),
                persist_future=getattr(repository, "persist_future_calendar", None),
            )
            signal_session = history[-1].session_date
            if not evaluation_only_effective(signal_session):
                self._run_history_backfill(alpaca, None, now)
                self._run_signal_loss_rollup(signal_session, now)
                self._record_evaluation_only_success(
                    repository, cadence_identity, now, signal_session, activation[0],
                )
                return PlanOnlyCycleResult(strategy_frozen=True)
            repository.persist_activation_calendar(sessions=activation, recorded_at=now)
            try:
                marker = repository.reserve_evaluation_cut(
                    signal_session=signal_session, mode=CUT_MODE_EVALUATION_ONLY,
                    activation_event_id=frozen.activation_event_id, reserved_at=now,
                )
            except CutModeConflict:
                # A freeze inside a publication cut: that population stands (Q11).
                _LOGGER.warning(
                    "%s signal_session=%s mode=EVALUATION_ONLY; the publication population "
                    "stands, nothing is evaluated for this session.", CUT_MODE_CONFLICT,
                    signal_session.isoformat(),
                )
                # A pending Shadow retry of the publication cut keeps its bound (item 3).
                _shadow_code, shadow_pending = self._plan_shadow(
                    repository, release=frozen.release, signal_session=signal_session,
                    now=now, inputs=None, source=None, champion_conflict=False,
                )
                self._refresh_then_mature(
                    repository, alpaca, None, now, signal_session=signal_session,
                    pass_kind="UPKEEP",
                )
                self._run_signal_loss_rollup(signal_session, now)
                self._record_evaluation_only_success(
                    repository, cadence_identity, now, signal_session, activation[0],
                    retry_soon=shadow_pending,
                )
                return PlanOnlyCycleResult(strategy_frozen=True)
            massive = self._massive_builder(
                self._settings.massive_api_key or "", self._settings.massive_base_url
            )
            population = self._evaluation_only_population(
                repository, frozen=frozen, marker=marker, history=history,
                activation=activation, now=now, massive=massive,
            )
            if population is None:
                # Discovery enrichment still pending: come back on the progress cadence.
                repository.persist_evaluation_only_state(
                    identity=cadence_identity,
                    state=EvaluationOnlyState("PROGRESS", now, now + _PROGRESS_INTERVAL, None),
                )
                return PlanOnlyCycleResult(strategy_frozen=True)
            evaluated, shadow_pending = population
            self._refresh_then_mature(
                repository, alpaca, massive, now, signal_session=signal_session,
                pass_kind="CUT_SECOND_PASS" if evaluated else "UPKEEP",
            )
            self._run_signal_loss_rollup(signal_session, now)
            self._record_evaluation_only_success(
                repository, cadence_identity, now, signal_session, activation[0],
                retry_soon=shadow_pending,
            )
            _LOGGER.info(
                "EVALUATION_ONLY_CUT signal_session=%s evaluated=%d activation_event=%s; "
                "no plan published, entry authority disabled.",
                signal_session.isoformat(), evaluated, frozen.activation_event_id,
            )
            return PlanOnlyCycleResult(strategy_frozen=True)
        except Exception as error:
            try:
                repository.persist_evaluation_only_state(identity=cadence_identity, state=(
                    EvaluationOnlyState("FAILURE", now, now + _FAILURE_RETRY_INTERVAL, None)
                ))
            except Exception as state_error:
                # Never mask the cut's own failure; the reserved FAILURE state stands.
                _LOGGER.error("EVALUATION_ONLY_STATE_WRITE_FAILED error=%s cut_error=%s",
                              type(state_error).__name__, type(error).__name__)
            raise
        finally:
            try:
                if alpaca is not None:
                    alpaca.close()
            finally:
                if massive is not None:
                    massive.close()

    def _record_evaluation_only_success(
        self, repository: Any, identity: SourceIdentity, now: datetime, signal_session: date,
        next_session: MarketSession, *, retry_soon: bool = False,
    ) -> None:
        """``retry_soon``: a Shadow attempt is pending, so come back on the failure
        interval (the Shadow bound still applies; the population is never recomputed)."""
        repository.persist_evaluation_only_state(identity=identity, state=EvaluationOnlyState(
            "SUCCESS", now,
            _success_retry_after(
                now,
                probe=_FAILURE_RETRY_INTERVAL if retry_soon else _SUCCESS_PROBE_INTERVAL,
                signal_session=signal_session, next_session=next_session,
            ),
            signal_session,
        ))

    def _evaluation_only_population(
        self, repository: Any, *, frozen: EvaluationOnlyRelease, marker: Any,
        history: tuple[MarketSession, ...], activation: tuple[MarketSession, MarketSession],
        now: datetime, massive: ClosableDailyBarsSource,
    ) -> tuple[int, bool] | None:
        """Universe, Champion evaluation (publish=False) and Shadow planning of the cut.

        Returns (evaluations written this cycle, Shadow retry pending), or None while
        discovery enrichment is pending. An already verified evidence population is never
        recomputed: the first cut is never overwritten (Q11).
        """
        release = frozen.release
        signal_session = history[-1].session_date
        universe_policy = paper_universe_policy(signal_session)
        universe = None
        if self._settings.universe_discovery_enabled:
            discovery_processed = repository.has_processed_discovery(
                signal_session=signal_session, discovery_version=DISCOVERY_VERSION,
            )
            pending = self._run_discovery(
                repository, massive, signal_session=signal_session, history=history,
                now=now, discovery_processed=discovery_processed,
                universe_policy=universe_policy, record_cut=False,
            )[3]
            if pending:
                return None
            universe = repository.resolve_evidence_research_universe(
                signal_session=signal_session,
                discovery_version=DISCOVERY_VERSION,
                assessment_version=ASSESSMENT_VERSION,
                base_universe_version=self._inputs.universe_version,
                core_symbols=self._inputs.symbols,
                core_buckets=self._inputs.universe_buckets,
                recorded_at=now,
                marker=marker,
            )
            target_symbols = universe.symbols
            target_buckets = dict(universe.buckets)
            universe_version = f"{universe.policy_version}:{universe.decision_hash[:12]}"
            universe_release_hash: str | None = universe.decision_hash
            universe_origins = universe.origins
        else:
            target_symbols = self._inputs.symbols
            target_buckets = dict(self._inputs.universe_buckets)
            universe_version = self._inputs.universe_version
            universe_release_hash = None
            universe_origins = None
        status = repository.evaluation_only_output_status(
            signal_session=signal_session, symbols=target_symbols,
        )
        evaluated = 0
        source = _MemoizedDailyBarsSource(massive)
        computed = status != CHAMPION_OUTPUT_VERIFIED
        if computed:
            self._record_cut_work(repository, signal_session, now)
            workflow = self._workflow_builder(
                source, _EvaluationOnlyChampionRepository(
                    repository, activation_event_id=frozen.activation_event_id,
                ),
                release=release,
            )
            universe_sectors = self._freeze_sector_classification(
                repository, signal_session=signal_session,
                members=tuple((symbol, target_buckets[symbol]) for symbol in target_symbols),
                now=now,
            )
            arguments: dict[str, Any] = (
                {} if universe_sectors is None else {"universe_sectors": universe_sectors}
            )
            if universe_origins is not None:
                arguments["universe_origins"] = universe_origins
            summary = workflow.run(
                symbols=target_symbols,
                universe_version=universe_version,
                universe_buckets=target_buckets,
                history_sessions=history,
                activation_sessions=activation,
                portfolio=self._inputs.portfolio,
                now=now,
                held_symbols=repository.active_champion_plan_symbols(),
                holdings_policy=repository,
                publish=False,
                **arguments,
            )
            _validate_champion_summary(
                summary, signal_session=signal_session,
                expected_evaluations=len(target_symbols),
            )
            if summary.published_plan_hashes or summary.published_plan_hash is not None:
                raise RuntimeError("An evaluation-only cut reported a published plan.")
            evaluated = summary.evaluated
            if repository.evaluation_only_output_status(
                signal_session=signal_session, symbols=target_symbols,
            ) != CHAMPION_OUTPUT_VERIFIED:
                raise RuntimeError("Evaluation-only durable output is incomplete.")
        research_population = (
            universe is not None and (
                universe.research_population_complete if universe_origins is not None
                else len(target_symbols) == PAPER_RESEARCH_UNIVERSE_SIZE
                and universe.nomination_coverage_complete
            )
        )
        shadow_pending = False
        if self._shadow_coordinator is not None and research_population:
            # Q10: an admitted generation keeps planning under the unchanged identity;
            # only the governor's promotion is blocked while FROZEN.
            shadow_code, shadow_pending = self._plan_shadow(
                repository, release=release, signal_session=signal_session, now=now,
                inputs={
                    "symbols": target_symbols,
                    "universe_version": universe_version,
                    "universe_buckets": target_buckets,
                    "universe_release_hash": universe_release_hash,
                    "history_sessions": history,
                    "activation_sessions": activation,
                },
                source=source if computed else None,
                champion_conflict=False,
            )
            if shadow_code is not None:
                _LOGGER.warning("EVALUATION_ONLY_SHADOW signal_session=%s code=%s",
                                signal_session.isoformat(), shadow_code)
        return evaluated, shadow_pending

    def _run_frozen_upkeep(self, now: datetime) -> PlanOnlyCycleResult:
        """Strategy frozen: publish nothing, keep release-independent upkeep running.

        History backfill (benchmark and traded-symbol forward bars included) and
        the signal-loss rollup need no active release, so they run at most every
        ``_FROZEN_UPKEEP_INTERVAL``. Champion, Shadow, discovery, the study and
        event context need a release and are skipped. No release-keyed
        planner_runtime_state is read or written, so no reservation can be left
        behind. A calendar failure raises as it would unfrozen and stays reported
        as unresolved until the next attempt succeeds.
        """
        deferred = self._cadence.frozen_upkeep_deferred(now)
        if deferred is not None:
            return deferred
        assert self._settings.alpaca_paper_api_key
        assert self._settings.alpaca_paper_api_secret
        alpaca: ReadOnlyCalendarSource | None = None
        try:
            alpaca = self._alpaca_builder(
                self._settings.alpaca_paper_api_key,
                self._settings.alpaca_paper_api_secret,
                self._settings.alpaca_trading_base_url,
                order_submission_enabled=False,
            )
            history, _activation = _calendar_windows(alpaca, now)
            self._run_history_backfill(alpaca, None, now)
            self._run_signal_loss_rollup(history[-1].session_date, now)
        finally:
            if alpaca is not None:
                alpaca.close()
        self._cadence.record_frozen_upkeep_success()
        _LOGGER.info("PAPER_STRATEGY_FROZEN no new plans; daily-bar upkeep ran.")
        return PlanOnlyCycleResult(strategy_frozen=True)

    def _plan_shadow(
        self, repository: PlanOnlyRepository, *, release: StrategyRelease,
        signal_session: date, now: datetime,
        inputs: Mapping[str, Any] | None, source: DailyBarsSource | None,
        champion_conflict: bool,
    ) -> tuple[str | None, bool]:
        """Run or retry Shadow planning once; return (reason code, retry pending).

        Bounded (``_SHADOW_PLANNING_MAX_ATTEMPTS``, and only before the first
        activation session opens), idempotent (a completed pair is re-validated,
        never duplicated) and never re-runs Champion. ``source`` is the provider
        cut Champion used in this same cycle; otherwise the coordinator rebuilds
        the published cut from durable rows. If the session's inputs were revised
        after publication, or that cut cannot be rebuilt exactly, Shadow closes
        for the session instead of planning on different data.

        Attempts, completion and close are append-only audit rows, so a planner
        restart resumes the same bound instead of resetting it. If that durable
        progress cannot be read or an attempt cannot be reserved, nothing runs.
        """
        from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

        coordinator = self._shadow_coordinator
        if coordinator is None:
            return None, False
        progress_reader = getattr(repository, "shadow_planning_progress", None)
        recorder = getattr(repository, "record_shadow_planning_event", None)
        durable = progress_reader is not None and recorder is not None
        key: tuple[object, ...] = (
            release.strategy_id, release.version, release.parameter_hash, signal_session,
        )
        if evaluation_only_effective(signal_session):
            # W-47 Part B (19.9.3): retry state scoped to the full source identity.
            key = (*SourceIdentity.for_release(release, signal_session).as_json().values(),
                   signal_session)
        state = self._cadence.shadow_session(key)
        if state is None:
            if inputs is None:
                return None, False
            attempts, outcome = 0, None
            if durable and progress_reader is not None:
                try:
                    attempts, outcome = progress_reader(signal_session=signal_session)
                except Exception as error:
                    _LOGGER.error(
                        "SHADOW_PLANNING_FAILED_CLOSED signal_session=%s "
                        "reason=PROGRESS_UNREADABLE error=%s; nothing run this cycle.",
                        signal_session.isoformat(), type(error).__name__,
                    )
                    return SHADOW_PLANNING_FAILED_CLOSED, True
            state = _ShadowSessionState(
                key=key, inputs=dict(inputs),
                deadline=inputs["activation_sessions"][0].open_at,
                champion_conflict=champion_conflict,
                attempts=attempts, outcome=outcome or "PENDING",
            )
            self._cadence.start_shadow_session(state)

        def record(event: str, reason: str | None) -> bool:
            if not durable or recorder is None:
                return True
            try:
                recorder(signal_session=signal_session, event=event,
                         attempt=state.attempts, reason=reason, occurred_at=now)
            except Exception as error:
                _LOGGER.error(
                    "SHADOW_PLANNING_PROGRESS_WRITE_FAILED signal_session=%s event=%s error=%s",
                    signal_session.isoformat(), event, type(error).__name__,
                )
                return False
            return True
        if state.outcome == "COMPLETE":
            return None, False
        if state.outcome == "FAILED_CLOSED":
            return SHADOW_PLANNING_FAILED_CLOSED, False

        def close(reason: str) -> tuple[str, bool]:
            state.outcome = "FAILED_CLOSED"
            state.reasons.append(reason)
            record("CLOSED", reason)
            _LOGGER.error(
                "SHADOW_PLANNING_FAILED_CLOSED signal_session=%s attempts=%d reason=%s; "
                "Shadow session closed, Champion planning unchanged.",
                signal_session.isoformat(), state.attempts, reason,
            )
            return SHADOW_PLANNING_FAILED_CLOSED, False

        if source is None and (state.champion_conflict or champion_conflict):
            return close("CHAMPION_INPUTS_REVISED_SINCE_CUT")
        if state.inputs["universe_release_hash"] is None:
            return close("UNIVERSE_RELEASE_MISSING")
        if state.attempts >= _SHADOW_PLANNING_MAX_ATTEMPTS:
            return close("RETRY_LIMIT")
        if now >= state.deadline:
            return close("ACTIVATION_SESSION_OPEN")
        state.attempts += 1
        # Reserve the attempt durably before running it: a crash mid-attempt counts.
        if not record("STARTED", None):
            state.attempts -= 1
            return SHADOW_PLANNING_FAILED_CLOSED, True
        try:
            if source is not None:
                result = coordinator.run(source=source, base_release=release,
                                         now=now, **state.inputs)
            else:
                rebuild = getattr(coordinator, "run_from_published_cut", None)
                if rebuild is None:
                    return close("PUBLISHED_CUT_UNSUPPORTED")
                result = rebuild(base_release=release, now=now, **state.inputs)
            if getattr(result, "status", None) == "FAILED_CLOSED":
                raise RuntimeError("Shadow close planning failed closed.")
        except ShadowEvidenceError:
            return close("PUBLISHED_CUT_UNAVAILABLE")
        except Exception as error:
            state.reasons.append(type(error).__name__)
            _LOGGER.error(
                "SHADOW_PLANNING_FAILED_CLOSED signal_session=%s attempt=%d/%d error=%s; "
                "Champion planning unchanged.",
                signal_session.isoformat(), state.attempts, _SHADOW_PLANNING_MAX_ATTEMPTS,
                type(error).__name__,
            )
            if state.attempts >= _SHADOW_PLANNING_MAX_ATTEMPTS:
                return close("RETRY_LIMIT")
            return (
                SHADOW_PLANNING_RETRY_PENDING if state.attempts == 1
                else SHADOW_PLANNING_FAILED_CLOSED
            ), True
        state.outcome = "COMPLETE"
        record("COMPLETED", None)
        return None, False

    def _record_processed(
        self, repository: PlanOnlyRepository, *, release: StrategyRelease,
        signal_session: date, now: datetime, coverage_complete: bool,
        degraded: tuple[str, ...], retry_post_publication: bool,
        next_session: MarketSession | None,
    ) -> None:
        """Record the session as processed for Champion, whatever later steps did.

        W-19: the wake-up is the earlier of the probe (4 h idle, or the 15-minute
        post-publication retry) and the next session's cut time, ``close_at`` of
        the session after ``signal_session`` plus ``_BAR_CLOSE_DELAY``. The cut is
        therefore anchored on the market calendar, never on when this cycle ran.
        """
        probe = _SUCCESS_PROBE_INTERVAL
        if retry_post_publication and self._cadence.reserve_post_publication_retry(
            signal_session, release=release,
        ):
            # Retry only the failed step soon; Champion output is never recomputed.
            probe = _FAILURE_RETRY_INTERVAL
        retry_after = _success_retry_after(
            now, probe=probe, signal_session=signal_session, next_session=next_session,
        )
        repository.persist_plan_only_runtime_state(state=PlanOnlyRuntimeState(
            outcome="SUCCESS", updated_at=now, retry_after=retry_after,
            signal_session=signal_session, nomination_coverage_complete=coverage_complete,
        ))
        self._cadence.record_success(
            signal_session, now, release=release,
            nomination_coverage_complete=coverage_complete,
            degraded_reason_codes=degraded, retry_after=retry_after,
        )

    def _record_cut_work(self, repository: object, signal_session: date, now: datetime) -> None:
        """W-47 Part B (14.1 item 6; fix round 1, item 2): this cycle does cut work on a
        cut that is not yet complete; a revision other than the marker's is recorded, so
        the cut's provenance is judged. A completed cut's later cycles record nothing.
        Called before the work's first durable write (20.8.2 item 1); a new release write
        is recorded by the repository, in the release's own transaction."""
        if not evaluation_only_effective(signal_session):
            return
        record = getattr(repository, "record_evaluation_cut_work", None)
        if record is not None:
            record(signal_session=signal_session, at=now)

    def _record_cut_started(
        self, repository: PlanOnlyRepository, signal_session: date, now: datetime,
    ) -> None:
        """W-19: first cycle doing cut work for the session (idempotent; measures only)."""
        record = getattr(repository, "record_plan_only_cut_started", None)
        if record is None:
            return
        try:
            record(signal_session=signal_session, started_at=now)
        except Exception as error:
            _LOGGER.warning("PLANNER_CUT_TIME_NOT_RECORDED stage=started signal_session=%s "
                            "error=%s", signal_session.isoformat(), type(error).__name__)

    def _record_cut_finished(
        self, repository: PlanOnlyRepository, signal_session: date, now: datetime,
    ) -> None:
        """W-19: the cycle that recorded the Champion output for the session ended."""
        record = getattr(repository, "record_plan_only_cut_finished", None)
        if record is None:
            return
        finished_at = max(self._clock(), now)
        try:
            record(signal_session=signal_session, finished_at=finished_at)
        except Exception as error:
            _LOGGER.warning("PLANNER_CUT_TIME_NOT_RECORDED stage=finished signal_session=%s "
                            "error=%s", signal_session.isoformat(), type(error).__name__)
        else:
            _LOGGER.info("PLANNER_CUT_FINISHED signal_session=%s finished_at=%s",
                         signal_session.isoformat(), finished_at.isoformat())

    def _run_history_backfill(self, alpaca: ReadOnlyCalendarSource | None,
                              massive: ClosableDailyBarsSource | None,
                              now: datetime) -> HistoryBackfillResult | None:
        # Runs only after durable, verified Champion output; bounded and must
        # never turn that success into a failure.
        if self._history_backfill is not None and alpaca is not None:
            try:
                return self._history_backfill.run(
                    calendar_source=alpaca, massive=massive, now=now,
                    extra_symbols=self._inputs.symbols,
                    massive_builder=lambda: self._massive_builder(
                        self._settings.massive_api_key or "", self._settings.massive_base_url),
                )
            except Exception as error:
                _LOGGER.error("History backfill failed after planner success; error=%s",
                              type(error).__name__)
        return None

    def _refresh_then_mature(
        self, repository: object, alpaca: ReadOnlyCalendarSource | None,
        massive: ClosableDailyBarsSource | None, now: datetime, *, signal_session: date,
        pass_kind: str,
    ) -> object | None:
        """Forward refresh, then (W-47 Part B, B-2 step 6; 18.2) a second, idempotent
        maturation pass with its pass row, both modes.

        Before the Part B switch only the refresh runs (byte-identical to main). The pass
        runs only when the refresh attempted every pending-outcome target; otherwise no
        pass row is written and the next cycle repeats it. A pass that withheld its row
        (split lookups cut short, 21.2) is repeated the same way: the idle probe after a
        success runs an UPKEEP pass every 4 hours until the next cut. Never raises.
        """
        if not evaluation_only_effective(signal_session):
            self._run_history_backfill(alpaca, massive, now)
            return None
        refresh_started_at = self._clock()
        result = self._run_history_backfill(alpaca, massive, now)
        run_pass = getattr(repository, "run_maturation_pass", None)
        if run_pass is None or result is None or not result.refresh_completed:
            _LOGGER.warning(
                "MATURATION_PASS_NOT_RUN signal_session=%s refresh=%s",
                signal_session.isoformat(),
                "none" if result is None else result.status,
            )
            return None
        splits = _LazySplitSource(lambda: self._massive_builder(
            self._settings.massive_api_key or "", self._settings.massive_base_url))
        try:
            return cast(object, run_pass(
                refresh_started_at=refresh_started_at, pass_kind=pass_kind,
                refresh_targets=result.pending_targets,
                refresh_failed_targets=result.pending_failed,
                clock=self._clock, split_source=splits,
            ))
        except Exception as error:
            _LOGGER.error("MATURATION_PASS_FAILED signal_session=%s error=%s",
                          signal_session.isoformat(), type(error).__name__)
            return None
        finally:
            splits.close()

    def _run_signal_loss_rollup(self, signal_session: date, now: datetime) -> None:
        # W-17 telemetry after durable planner SUCCESS: it measures, and its failure
        # never turns the recorded success into a failure or a recompute.
        if self._signal_loss_rollup is None or not self._settings.signal_loss_rollup_enabled:
            return
        try:
            self._signal_loss_rollup.run(signal_session=signal_session, now=now)
        except Exception as error:
            _LOGGER.error("Signal-loss rollup failed after planner success; error=%s",
                          type(error).__name__)

    def _collect_event_context(self, signal_session: date, release: StrategyRelease) -> None:
        if self._event_context is not None and self._settings.event_context_enabled:
            try:
                self._event_context.collect(signal_session=signal_session,
                    strategy_id=release.strategy_id, strategy_version=release.version)
            except Exception:
                # Optional reporting context must never trip deterministic planner health.
                _LOGGER.error("Optional event context failed; deterministic planning unchanged.")

    def _capture_study_calendar(self, sessions: tuple[MarketSession, ...], now: datetime,
                                release: StrategyRelease) -> None:
        """Fail closed for the study only; never fail the planner cycle.

        An unexpected exception (or a failed failure record) is a degraded,
        bounded-retry step like PS-073: the capture runs again on every
        non-deferred cycle and the planner reports
        PLAN_ONLY_POST_PUBLICATION_STEP_FAILED until it succeeds.
        """
        if self._cancellation_study is not None:
            try:
                self._cancellation_study.calendar_received(sessions=sessions, now=now,
                                                           release=release)
            except (SQLAlchemyError, ValueError, RuntimeError):
                try:
                    self._cancellation_study.record_failure(stage="CALENDAR", now=now,
                                                            signal_session=None)
                except Exception as error:
                    self._study_calendar_failed = True
                    _LOGGER.error("Cancellation study failure record failed; error=%s",
                                  type(error).__name__)
                    return
                _LOGGER.error("Cancellation study calendar freeze failed; study not enabled.")
            except Exception as error:
                self._study_calendar_failed = True
                _LOGGER.error(
                    "POST_PUBLICATION_STEP_FAILED step=study_calendar error=%s; "
                    "study not enabled, Champion planning unchanged.",
                    type(error).__name__,
                )

    def _freeze_sector_classification(
        self,
        repository: object,
        *,
        signal_session: date,
        members: tuple[tuple[str, str], ...],
        now: datetime,
    ) -> Mapping[str, SectorClassification] | None:
        """Fetch, archive and freeze the session's canonical sectors once (N-05).

        Issuer-file failures never fail the planner: each one is recorded and
        leaves earlier classifications intact and new names UNKNOWN. Without a
        configured holdings source (test wiring) no classification is used.
        """
        load = getattr(repository, "sector_classification_for_session", None)
        persist = getattr(repository, "persist_sector_classification", None)
        if self._sector_holdings_builder is None or load is None or persist is None:
            return None
        frozen = cast(
            "Mapping[str, SectorClassification] | None", load(signal_session=signal_session)
        )
        if frozen is not None:
            return frozen
        try:
            client = self._sector_holdings_builder()
            try:
                fetch = client.fetch_all()
            finally:
                client.close()
        except Exception as error:
            _LOGGER.warning(
                "SECTOR_HOLDINGS_FETCH_FAILED signal_session=%s error=%s; every file is "
                "recorded unavailable (no membership inferred).",
                signal_session.isoformat(), type(error).__name__,
            )
            fetch = SectorHoldingsFetch(
                files=(),
                failures=tuple(
                    SectorHoldingsFetchFailure(
                        etf, holdings_url(etf), f"FETCH_ERROR_{type(error).__name__}", now,
                    )
                    for etf in SECTOR_ETFS
                ),
            )
        if not fetch.complete:
            _LOGGER.warning(
                "SECTOR_HOLDINGS_INCOMPLETE signal_session=%s missing=%s; earlier "
                "classifications kept, other names UNKNOWN.",
                signal_session.isoformat(),
                ",".join(item.etf for item in fetch.failures),
            )
        return cast(
            "Mapping[str, SectorClassification]",
            persist(
                signal_session=signal_session, members=members, fetch=fetch, recorded_at=now,
            ),
        )

    def _record_sector_policy_delta(
        self,
        repository: object,
        *,
        summary: ChampionRunSummary,
        signal_session: date,
        now: datetime,
    ) -> None:
        """Record the legacy-vs-sector admission delta; never a planner failure."""
        delta = summary.sector_policy_delta
        record = getattr(repository, "record_sector_policy_delta", None)
        if delta is None or record is None:
            return
        _LOGGER.info(
            "SECTOR_POLICY_DELTA signal_session=%s active=%s newly_blocked=%s "
            "newly_allowed=%s",
            signal_session.isoformat(), summary.sector_policy_active,
            ",".join(sorted(delta.newly_blocked)) or "-",
            ",".join(delta.newly_allowed) or "-",
        )
        try:
            record(
                signal_session=signal_session, delta=delta,
                active=summary.sector_policy_active, recorded_at=now,
            )
        except Exception as error:
            _LOGGER.warning(
                "SECTOR_POLICY_DELTA_NOT_RECORDED signal_session=%s error=%s; "
                "Champion output unchanged.",
                signal_session.isoformat(), type(error).__name__,
            )

    def _enroll_study_session(self, signal_session: date, now: datetime,
                              release: StrategyRelease) -> bool:
        """Return False only for an unexpected failure (a degraded post-publication step)."""
        if self._cancellation_study is not None:
            try:
                self._cancellation_study.enroll_published_session(
                    signal_session=signal_session, now=now, release=release)
            except (SQLAlchemyError, ValueError, RuntimeError):
                try:
                    self._cancellation_study.record_failure(stage="ENROLLMENT", now=now,
                                                            signal_session=signal_session)
                except Exception as error:
                    _LOGGER.error("Cancellation study failure record failed; error=%s",
                                  type(error).__name__)
                    return False
                _LOGGER.error("Cancellation study enrollment failed; coverage is incomplete.")
            except Exception as error:
                _LOGGER.error(
                    "POST_PUBLICATION_STEP_FAILED step=study_enrollment signal_session=%s "
                    "error=%s; Champion output unchanged.",
                    signal_session.isoformat(), type(error).__name__,
                )
                return False
        return True


class DefaultWorkerRuntimeFactory:
    """Default runtime supports PLAN_ONLY and explicitly gated autonomous Paper."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        massive_builder: MassiveClientBuilder = MassiveClient,
        alpaca_builder: AlpacaCalendarClientBuilder = AlpacaPaperClient,
        repository_builder: ChampionRepositoryBuilder | None = None,
        workflow_builder: ChampionWorkflowBuilder = ChampionDailyWorkflow,
        authority_builder: PaperStrategyAuthorityBuilder | None = None,
        cadence: ProcessLocalPlanOnlyCadence | None = None,
        paper_runtime_factory: PaperRuntimeFactory | None = None,
        shadow_coordinator_builder: ShadowCloseCoordinatorBuilder | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._massive_builder = massive_builder
        self._alpaca_builder = alpaca_builder
        self._repository_builder = repository_builder or _postgres_repository
        self._default_repository = repository_builder is None
        self._workflow_builder = workflow_builder
        self._authority_builder = authority_builder or _postgres_strategy_authority
        self._cadence = cadence or ProcessLocalPlanOnlyCadence()
        self._shadow_coordinator_builder = (
            _postgres_shadow_close_coordinator
            if shadow_coordinator_builder is None and repository_builder is None
            else shadow_coordinator_builder
        )
        if paper_runtime_factory is None:
            from swing_trading_assistant.paper_worker_runtime import (
                PostgresPaperRuntimeFactory,
            )

            paper_runtime_factory = PostgresPaperRuntimeFactory()
        self._paper_runtime_factory = paper_runtime_factory

    def create_plan_only(self, settings: Settings) -> PlanOnlyRunner:
        _require_plan_only_settings(settings)
        event_context = None
        if settings.event_context_enabled:
            from swing_trading_assistant.event_sources import EventSourceClient

            event_context = EventContextPlanner(
                PostgresEventContextRepository(build_session_factory(settings)),
                EventSourceClient(settings.massive_api_key),
            )
        return ChampionPlanOnlyRunner(
            settings=settings,
            inputs=parse_plan_only_inputs(self._env),
            massive_builder=self._massive_builder,
            alpaca_builder=self._alpaca_builder,
            repository_builder=self._repository_builder,
            workflow_builder=self._workflow_builder,
            authority=self._authority_builder(settings),
            cadence=self._cadence,
            shadow_coordinator=(
                None
                if self._shadow_coordinator_builder is None
                else self._shadow_coordinator_builder(settings)
            ),
            cancellation_study=(
                CancellationStudyPlanner(build_session_factory(settings))
                if settings.cancellation_study_enabled else None
            ),
            event_context=event_context,
            history_backfill=(
                HistoryBackfillRunner(
                    repository_factory=lambda: PostgresHistoryBackfillRepository(
                        build_session_factory(settings)),
                    config=HistoryBackfillConfig.from_env(self._env),
                ) if self._default_repository else None
            ),
            # Free issuer holdings files for the N-05 sector classification.
            sector_holdings_builder=(
                SpdrHoldingsClient if self._default_repository else None
            ),
            # W-17: the engine is built per run and disposed afterwards.
            signal_loss_rollup=(
                SignalLossRollup(lambda: build_session_factory(settings))
                if self._default_repository and settings.signal_loss_rollup_enabled
                else None
            ),
        )

    def create_paper(
        self, settings: Settings, *, order_submission_enabled: bool
    ) -> PaperWorkerRuntime:
        return self._paper_runtime_factory.create_paper(
            settings,
            order_submission_enabled=order_submission_enabled,
        )

    def close(self) -> None:
        close = getattr(self._paper_runtime_factory, "close", None)
        if callable(close):
            close()


def _calendar_windows(
    source: ReadOnlyCalendarSource, now: datetime,
    *, persist_coverage: Callable[..., None] | None = None,
    persist_future: Callable[..., None] | None = None,
    study_calendar: Callable[[tuple[MarketSession, ...]], None] | None = None,
) -> tuple[tuple[MarketSession, ...], tuple[MarketSession, MarketSession]]:
    lookahead = _CALENDAR_LOOKAHEAD
    calendar = normalize_market_calendar(
        source.calendar(
            (now - _CALENDAR_LOOKBACK).date(),
            (now + lookahead).date(),
        )
    )
    completed = tuple(session for session in calendar if now >= session.close_at + _BAR_CLOSE_DELAY)
    if len(completed) < _HISTORY_SESSION_COUNT:
        raise RuntimeError("Provider calendar lacks the required completed sessions.")
    signal_session = completed[-1]
    future = tuple(
        session for session in calendar if session.session_date > signal_session.session_date
    )
    if len(future) < 2:
        raise RuntimeError("Provider calendar lacks two activation sessions.")
    if persist_coverage is not None:
        persist_coverage(sessions=calendar, requested_start=(now - _CALENDAR_LOOKBACK).date(),
                         requested_end=(now + lookahead).date(), recorded_at=now)
    if persist_future is not None:
        persist_future(sessions=calendar, recorded_at=now)
    if study_calendar is not None:
        study_calendar(calendar)
    return completed[-_HISTORY_SESSION_COUNT:], (future[0], future[1])


def next_cut_at(next_session: MarketSession) -> datetime:
    """When the cut for ``next_session`` may start: the first instant at which
    ``_calendar_windows`` counts it as completed (``close_at + _BAR_CLOSE_DELAY``)."""
    return next_session.close_at + _BAR_CLOSE_DELAY


def _success_retry_after(
    now: datetime, *, probe: timedelta, signal_session: date,
    next_session: MarketSession | None,
) -> datetime:
    """W-19: the wake-up after a SUCCESS for ``signal_session``.

    The earlier of ``now + probe`` and the next session's cut time, so the next
    cut starts at the first loop tick at or after ``close + 20 min`` however late
    this cycle ran. A missing or inconsistent next session (not after
    ``signal_session``, or a cut time already passed, which the completed-session
    rule makes impossible for a consistent calendar) falls back to a short probe.
    """
    cut_at = None if next_session is None else next_cut_at(next_session)
    if (next_session is None or cut_at is None
            or next_session.session_date <= signal_session or cut_at <= now):
        _LOGGER.warning(
            "%s signal_session=%s; next cut time unknown, probing every %d minutes.",
            NEXT_CUT_CALENDAR_UNKNOWN, signal_session.isoformat(),
            int(_NEXT_CUT_UNKNOWN_PROBE_INTERVAL.total_seconds() // 60),
        )
        return now + min(probe, _NEXT_CUT_UNKNOWN_PROBE_INTERVAL)
    return min(now + probe, cut_at)


def _champion_output_status(
    repository: PlanOnlyRepository, *, signal_session: date, symbols: tuple[str, ...],
) -> str | None:
    status_reader = getattr(repository, "champion_output_status", None)
    if status_reader is None:
        return None
    status = status_reader(signal_session=signal_session, symbols=symbols)
    return status if isinstance(status, str) else None


def _degraded_codes(
    *, champion_conflict: bool, post_step_failed: bool, shadow_code: str | None,
    release_refused: bool = False,
) -> tuple[str, ...]:
    return tuple(code for code, present in (
        (CHAMPION_CONFLICT_AFTER_PUBLICATION, champion_conflict),
        (POST_PUBLICATION_STEP_FAILED, post_step_failed),
        (shadow_code or "", shadow_code is not None),
        (RELEASE_BINDING_REFUSED, release_refused),
    ) if present)


def _validate_champion_summary(
    summary: ChampionRunSummary,
    *,
    signal_session: date,
    expected_evaluations: int,
) -> None:
    if summary.submission_attempted:
        raise RuntimeError("PLAN_ONLY workflow reported an execution side effect.")
    if (summary.published_plan_symbol is None) != (summary.published_plan_hash is None):
        raise RuntimeError("PLAN_ONLY workflow returned an incomplete plan identity.")
    if len(summary.published_plan_symbols) != len(summary.published_plan_hashes):
        raise RuntimeError("PLAN_ONLY workflow returned incomplete plan identities.")
    if len(summary.published_plan_hashes) > 12:
        raise RuntimeError("PLAN_ONLY workflow exceeded the Paper research plan limit.")
    if summary.signal_session != signal_session:
        raise RuntimeError("PLAN_ONLY workflow returned the wrong signal session.")
    if summary.quarantined > 0:
        raise RuntimeError("PLAN_ONLY workflow quarantined required output.")
    if (
        summary.evaluated != expected_evaluations
        or summary.accepted < 0
        or summary.rejected < 0
        or summary.accepted + summary.rejected != summary.evaluated
        or summary.capacity_skipped < 0
        or summary.quarantined < 0
    ):
        raise RuntimeError("PLAN_ONLY workflow returned inconsistent counts.")


def _required_positive_decimal(env: Mapping[str, str], name: str) -> Decimal:
    raw = env.get(name)
    if raw is None or not raw.strip():
        raise ConfigurationError(f"{name} is required for PLAN_ONLY mode.")
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as error:
        raise ConfigurationError(f"{name} must be a positive decimal number.") from error
    if not value.is_finite() or value <= 0:
        raise ConfigurationError(f"{name} must be a positive decimal number.")
    return value


def _load_universe_manifest(
    path: Path,
) -> tuple[tuple[str, ...], str, tuple[tuple[str, str], ...]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST cannot be read.") from error
    if len(raw.encode("utf-8")) > 64 * 1024:
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST exceeds the 64 KiB limit.")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST is not valid JSON.") from error
    try:
        schema_version = payload["schema_version"]
        universe_version = payload["universe_version"]
        reviewed_on = payload["reviewed_on"]
        policy_reference = payload["policy_reference"]
        entries = payload["entries"]
    except (KeyError, TypeError) as error:
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST is incomplete.") from error
    if (
        schema_version != 1
        or not isinstance(universe_version, str)
        or _UNIVERSE_VERSION.fullmatch(universe_version) is None
        or not isinstance(policy_reference, str)
        or policy_reference != "docs/02-trading-and-risk-policy.md#11-core-universe"
    ):
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST identity is invalid.")
    try:
        date.fromisoformat(reviewed_on)
    except (TypeError, ValueError) as error:
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST review date is invalid.") from error
    allowed_buckets = {
        "core_technology",
        "supply_chain",
        "adjacent_infrastructure",
        "technology_etf",
    }
    if not isinstance(entries, list):
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST entries must be an array.")
    symbols: list[str] = []
    buckets: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"symbol", "bucket"}:
            raise ConfigurationError("CORE_UNIVERSE_MANIFEST entry is invalid.")
        symbol = entry["symbol"]
        bucket = entry["bucket"]
        if (
            not isinstance(symbol, str)
            or symbol != symbol.strip().upper()
            or _SYMBOL.fullmatch(symbol) is None
            or not isinstance(bucket, str)
            or bucket not in allowed_buckets
        ):
            raise ConfigurationError("CORE_UNIVERSE_MANIFEST entry is invalid.")
        symbols.append(symbol)
        buckets.append((symbol, bucket))
    if not _MIN_MANIFEST_CORE_UNIVERSE <= len(symbols) <= _MAX_CORE_UNIVERSE or len(symbols) != len(
        set(symbols)
    ):
        raise ConfigurationError("CORE_UNIVERSE_MANIFEST must contain 50-80 unique valid symbols.")
    return tuple(symbols), universe_version, tuple(buckets)


def _require_plan_only_settings(settings: Settings) -> None:
    settings.validate()
    if not settings.provider_connectivity_enabled:
        raise ConfigurationError("PLAN_ONLY requires provider connectivity.")
    if settings.paper_order_submission_enabled or settings.live_execution_enabled:
        raise ConfigurationError("PLAN_ONLY requires every execution gate to be disabled.")


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("PLAN_ONLY cycle timestamp must be timezone-aware.")


def _postgres_repository(
    settings: Settings, *, release: StrategyRelease,
) -> PostgresChampionRepository:
    return PostgresChampionRepository(build_session_factory(settings), release=release)


def _postgres_strategy_authority(settings: Settings) -> PostgresPaperStrategyAuthority:
    return PostgresPaperStrategyAuthority(build_session_factory(settings))


def _postgres_shadow_close_coordinator(settings: Settings) -> ShadowCloseCoordinator:
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )
    from swing_trading_assistant.strategy.shadow_runtime import (
        PostgresShadowCloseCoordinator,
        PostgresShadowSourceEvaluationReader,
    )

    factory = build_session_factory(settings)
    repository = PostgresShadowChallengerRepository(factory)
    return PostgresShadowCloseCoordinator(
        repository=repository,
        sources=PostgresShadowSourceEvaluationReader(factory),
        factory=factory,
    )


class _EvaluationOnlyChampionRepository:
    """The Champion workflow's repository during an evaluation-only cut (B-2 step 4).

    Every outcome goes through ``persist_evaluation_only`` with the FROZEN activation
    row; the publication ``persist_outcome`` is unreachable from this cut.
    """

    def __init__(self, repository: Any, *, activation_event_id: Any) -> None:
        self._repository = repository
        self._activation_event_id = activation_event_id

    def persist_outcome(self, **values: Any) -> Any:
        return self._repository.persist_evaluation_only(
            **values, activation_event_id=self._activation_event_id,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repository, name)


class _LazySplitSource:
    """A provider client built only if a split lookup is needed, closed afterwards."""

    def __init__(self, builder: Callable[[], Any]) -> None:
        self._builder = builder
        self._client: Any = None

    def reference_splits(self, symbol: str) -> Any:
        if self._client is None:
            self._client = self._builder()
        return self._client.reference_splits(symbol, max_seconds=MAX_SECONDS_PER_LOOKUP)

    @property
    def requests_made(self) -> int | None:
        return 0 if self._client is None else getattr(self._client, "requests_made", None)

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None


class _MemoizedDailyBarsSource:
    """Share one exact close-time provider cut across Champion and Shadow."""

    def __init__(self, source: DailyBarsSource) -> None:
        self._source = source
        self._cache: dict[tuple[str, date, date], MassiveDailyBarsResponse] = {}

    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse:
        key = (symbol, start, end)
        if key not in self._cache:
            self._cache[key] = self._source.daily_bars_response(symbol, start, end)
        return self._cache[key]
