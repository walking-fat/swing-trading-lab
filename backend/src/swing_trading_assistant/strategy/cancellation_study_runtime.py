"""Bounded study wiring in the existing observer, without execution authority.

Qualified Shadow retains its existing scheduling and failure semantics. The study
uses only residual capacity, the same collector, and exact request-scoped cached
provider facts. A research gap never becomes a production-health override.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from typing import Protocol
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence.champion import _store_sessions
from swing_trading_assistant.persistence.paper_execution import (
    _hydrate_paper_trade_plan,
    _portfolio_policy_evidence_from_row,
)
from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot
from swing_trading_assistant.strategy.cancellation_study import (
    MINIMUM_PAIRS_PER_WINDOW,
    CancellationStudyManifest,
    CancellationStudyPlan,
    StudyReferenceExcluded,
    study_window_id,
)
from swing_trading_assistant.strategy.cancellation_study_repository import (
    PostgresCancellationStudyRepository,
)
from swing_trading_assistant.strategy.release import StrategyRelease
from swing_trading_assistant.strategy.shadow_challenger import (
    PRODUCTION_PLANNING_POLICY_HASH,
    ShadowCohort,
    ShadowCycleCursor,
    ShadowIntervalSettlementFacts,
    ShadowLifecycle,
    ShadowObservationPlan,
    ShadowPendingSettlement,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    ShadowValuationRequest,
    shadow_canonical_json,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    MAX_SHADOW_PLANS_PER_CYCLE,
    MAX_SHADOW_SYMBOLS_PER_CYCLE,
    ShadowBatchQuoteSource,
    ShadowIntervalEvidence,
    ShadowIntervalSource,
    ShadowObservationCycleResult,
    ShadowObservationRepository,
    ShadowObservationRunner,
    ShadowPlanContextSource,
    ShadowPlanCycleContext,
    ShadowWorkerEvidence,
)

_LOGGER = logging.getLogger(__name__)

# W-45 enrollment notices: diagnostic rows, stored once per signal session under
# a version-scoped stage (not failures, not health). Exclusions are stored once
# per production plan under a study-scoped stage so each window counts its own.
SKIPPED_STAGE_PREFIX = "SKIPPED:"
EXCLUSION_STAGE_PREFIX = "EXCLUDED:"
NO_MANIFEST_FOR_LIVE_VERSION = "STUDY_NO_MANIFEST_FOR_LIVE_VERSION"
MANIFEST_VERSION_MISMATCH = "STUDY_MANIFEST_VERSION_MISMATCH"
SESSION_BEFORE_WINDOW = "STUDY_SESSION_BEFORE_WINDOW"
SESSION_AFTER_WINDOW = "STUDY_SESSION_AFTER_WINDOW"


class StudyObservationRepository(ShadowObservationRepository, Protocol):
    def record_runtime_failure(
        self, *, stage: str, now: datetime, signal_session: date | None, reason: str
    ) -> None: ...

    def select_cycle(
        self,
        *,
        now: datetime,
        reserved_plan_ids: tuple[UUID, ...],
        reserved_symbols: tuple[str, ...],
        max_plans: int,
        max_symbols: int,
    ) -> tuple[ShadowCycleCursor, ...]: ...

    def record_gap(self, *, plan_ids: tuple[UUID, ...], now: datetime, reason: str) -> None: ...

    def expire_waiting_plans(self, *, now: datetime) -> int: ...

    def observation_due_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]: ...


class _CycleSources:
    """Cache exact provider scopes, never timestamps synthesized for another read."""

    def __init__(
        self,
        quotes: ShadowBatchQuoteSource,
        intervals: ShadowIntervalSource,
        contexts: ShadowPlanContextSource,
    ) -> None:
        self.quotes = quotes
        self.intervals = intervals
        self.contexts = contexts
        self.snapshots: dict[str, AlpacaActivationSnapshot] = {}
        self.evidence: dict[tuple[object, ...], ShadowIntervalEvidence | None] = {}
        self.context_cache: dict[tuple[str, datetime], ShadowPlanCycleContext | None] = {}
        self.mark_cache: dict[tuple[str, datetime], ShadowValuationMark] = {}
        self.requested_plans: dict[UUID, str] = {}
        self.requested_marks: set[tuple[UUID, UUID, str, datetime]] = set()

    def reset(self) -> None:
        self.snapshots.clear()
        self.evidence.clear()
        self.context_cache.clear()
        self.mark_cache.clear()
        self.requested_plans.clear()
        self.requested_marks.clear()

    def activation_snapshots(self, symbols: Sequence[str]) -> dict[str, AlpacaActivationSnapshot]:
        missing = tuple(symbol for symbol in symbols if symbol not in self.snapshots)
        if missing:
            received = self.quotes.activation_snapshots(missing)
            if set(received) != set(missing):
                # Preserve the collector's malformed/partial-response handling.
                # Filtering unexpected symbols here would manufacture completeness.
                return {
                    **{
                        symbol: self.snapshots[symbol]
                        for symbol in symbols
                        if symbol in self.snapshots
                    },
                    **received,
                }
            self.snapshots.update(received)
        return {symbol: self.snapshots[symbol] for symbol in symbols if symbol in self.snapshots}

    def context_for_plan(
        self, *, plan: ShadowObservationPlan, now: datetime
    ) -> ShadowPlanCycleContext | None:
        self.requested_plans[plan.id] = plan.paper_plan.symbol
        # The injected production provider context is symbol/time scoped. Branch
        # lineage and cash/capacity checks remain in their own immutable stores.
        key = (plan.paper_plan.symbol, now)
        if key not in self.context_cache:
            self.context_cache[key] = self.contexts.context_for_plan(plan=plan, now=now)
        return self.context_cache[key]

    def _interval(
        self,
        kind: str,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        self.requested_plans[cursor.plan.id] = cursor.plan.paper_plan.symbol
        key = (
            kind,
            cursor.plan.paper_plan.symbol,
            cursor.lifecycle.state,
            cursor.lifecycle.last_evidence_cutoff_at,
            context.market_session,
            context.regular_window_started_at,
            context.regular_window_ended_at,
            observed_until,
        )
        if key not in self.evidence:
            method = (
                self.intervals.realtime_evidence
                if kind == "realtime"
                else self.intervals.interval_evidence
            )
            self.evidence[key] = method(
                cursor=cursor, context=context, observed_until=observed_until
            )
        return self.evidence[key]

    def realtime_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        return self._interval(
            "realtime", cursor=cursor, context=context, observed_until=observed_until
        )

    def interval_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        return self._interval(
            "settlement", cursor=cursor, context=context, observed_until=observed_until
        )

    def valuation_marks(
        self, *, requests: Sequence[ShadowValuationRequest], queried_at: datetime
    ) -> tuple[ShadowValuationMark, ...]:
        self.requested_marks.update(
            (request.program_id, request.instrument_id, request.symbol, request.point_at)
            for request in requests
        )
        missing = tuple(
            request
            for request in requests
            if (request.symbol, request.point_at) not in self.mark_cache
        )
        if missing:
            for mark in self.intervals.valuation_marks(requests=missing, queried_at=queried_at):
                if any(
                    (mark.program_id, mark.instrument_id, mark.symbol, mark.point_at)
                    == (request.program_id, request.instrument_id, request.symbol, request.point_at)
                    for request in missing
                ):
                    self.mark_cache[(mark.symbol, mark.point_at)] = mark
        # Program/instrument are envelope identities, not provider observations.
        # The original query time, request scope, hashes and price remain intact.
        return tuple(
            replace(
                self.mark_cache[(request.symbol, request.point_at)],
                program_id=request.program_id,
                instrument_id=request.instrument_id,
            )
            for request in requests
            if (request.symbol, request.point_at) in self.mark_cache
        )


class _SelectedStudyRepository:
    """A cycle-local view, not a second authority or selection population."""

    def __init__(
        self,
        repository: StudyObservationRepository,
        selected: tuple[ShadowCycleCursor, ...],
        valuations: tuple[ShadowValuationRequest, ...],
    ) -> None:
        self.repository = repository
        self.selected_ids = frozenset(cursor.plan.id for cursor in selected)
        self.observed_ids: set[UUID] = set()
        self.valuations = valuations
        self.raw_plan_ids: dict[UUID, UUID] = {}

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]:
        selected = tuple(
            cursor
            for cursor in self.repository.pending_plan_cursors(now=now)
            if cursor.plan.id in self.selected_ids
        )

        def ordering(cursor: ShadowCycleCursor) -> tuple[str, date, int, str]:
            plan = cursor.plan
            if not isinstance(plan, CancellationStudyPlan):
                raise ValueError("Study scheduling cannot introduce qualified plan identities.")
            return (plan.cohort.value, plan.signal_session, plan.selection_rank, str(plan.id))

        # Fairness chooses membership, never hypothetical portfolio admission order.
        return tuple(sorted(selected, key=ordering))

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]:
        pending = tuple(
            raw
            for raw in self.repository.pending_settlements(now=now)
            if raw.plan_id in self.selected_ids
        )
        self.raw_plan_ids.update({raw.id: raw.plan_id for raw in pending})
        return pending

    def append_cycle_facts(self, *, plan_id: UUID, facts: ShadowRawCycleFacts) -> ShadowLifecycle:
        result = self.repository.append_cycle_facts(plan_id=plan_id, facts=facts)
        self.observed_ids.add(plan_id)
        return result

    def capture_realtime_cycle(
        self, *, plan_id: UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement:
        result = self.repository.capture_realtime_cycle(plan_id=plan_id, facts=facts)
        self.observed_ids.add(plan_id)
        return result

    def finalize_cycle(
        self, *, raw_cycle_id: UUID, settlement: ShadowIntervalSettlementFacts
    ) -> ShadowLifecycle:
        result = self.repository.finalize_cycle(raw_cycle_id=raw_cycle_id, settlement=settlement)
        self.observed_ids.add(self.raw_plan_ids[raw_cycle_id])
        return result

    def pending_valuation_requests(self, *, now: datetime) -> tuple[ShadowValuationRequest, ...]:
        return self.valuations

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool:
        return self.repository.append_valuation_mark(mark)


class QualifiedAndStudyObserver:
    """One worker hook: original qualified work first, bounded study work second."""

    def __init__(
        self,
        *,
        qualified: ShadowObservationRepository,
        study: StudyObservationRepository,
        contexts: ShadowPlanContextSource,
        quotes: ShadowBatchQuoteSource,
        intervals: ShadowIntervalSource,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.qualified = qualified
        self.study = study
        self.contexts = contexts
        self.quotes = quotes
        self.intervals = intervals
        self.clock = clock
        self.last_study_status = "NOT_RUN"
        self._sources = _CycleSources(quotes, intervals, contexts)
        self._qualified_runner = ShadowObservationRunner(
            repository=qualified,
            contexts=self._sources,
            quotes=self._sources,
            intervals=self._sources,
            clock=clock,
        )

    def run(self, *, now: datetime, worker: ShadowWorkerEvidence) -> ShadowObservationCycleResult:
        sources = self._sources
        sources.reset()
        # Reserve all potentially requested qualified work, not merely successful
        # responses. Existing qualified batch limits are intentionally unchanged.
        reserved = self.qualified.pending_plan_cursors(now=now)
        reservation_known = True
        try:
            marks = self.qualified.pending_valuation_requests(now=now)
        except (SQLAlchemyError, ValueError):
            # The original collector suppresses valuation-store failures after
            # execution. Unknown residual capacity must stop only new study work.
            marks = ()
            reservation_known = False
        symbols = set(cursor.plan.paper_plan.symbol for cursor in reserved)
        symbols.update(mark.symbol for mark in marks)
        result = self._qualified_runner.run(now=now, worker=worker)
        reserved_ids = tuple(
            sorted({cursor.plan.id for cursor in reserved} | set(sources.requested_plans), key=str)
        )
        mark_identities = {
            (mark.program_id, mark.instrument_id, mark.symbol, mark.point_at) for mark in marks
        } | sources.requested_marks
        symbols.update(sources.requested_plans.values())
        symbols.update(identity[2] for identity in mark_identities)
        selected: tuple[ShadowCycleCursor, ...] = ()
        view: _SelectedStudyRepository | None = None
        try:
            if not reservation_known:
                self.last_study_status = "CAPACITY_UNKNOWN"
                self.study.record_runtime_failure(
                    stage="OBSERVATION",
                    now=now,
                    signal_session=None,
                    reason="QUALIFIED_CAPACITY_UNKNOWN",
                )
                self.study.record_gap(
                    plan_ids=tuple(
                        cursor.plan.id for cursor in self.study.observation_due_cursors(now=now)
                    ),
                    now=now,
                    reason="QUALIFIED_CAPACITY_UNKNOWN",
                )
                return result
            self.study.expire_waiting_plans(now=now)
            selected = self.study.select_cycle(
                now=now,
                reserved_plan_ids=reserved_ids,
                reserved_symbols=tuple(sorted(symbols)),
                max_plans=max(0, MAX_SHADOW_PLANS_PER_CYCLE - len(mark_identities)),
                max_symbols=MAX_SHADOW_SYMBOLS_PER_CYCLE,
            )
            remaining = max(
                0,
                MAX_SHADOW_PLANS_PER_CYCLE
                - len(reserved_ids)
                - len(mark_identities)
                - len(selected),
            )
            symbols.update(cursor.plan.paper_plan.symbol for cursor in selected)
            valuations: list[ShadowValuationRequest] = []
            for mark in self.study.pending_valuation_requests(now=now):
                if len(valuations) >= remaining:
                    break
                if mark.symbol not in symbols and len(symbols) >= MAX_SHADOW_SYMBOLS_PER_CYCLE:
                    continue
                # Qualified work exceeding the global residual budget yields no
                # study work, including same-symbol historical valuation calls.
                if len(symbols) > MAX_SHADOW_SYMBOLS_PER_CYCLE:
                    break
                symbols.add(mark.symbol)
                valuations.append(mark)
            view = _SelectedStudyRepository(self.study, selected, tuple(valuations))
            research = ShadowObservationRunner(
                repository=view,
                contexts=sources,
                quotes=sources,
                intervals=sources,
                clock=self.clock,
            ).run(now=now, worker=worker)
            self.last_study_status = research.status
        except (SQLAlchemyError, ValueError, RuntimeError):
            self.last_study_status = "FAILED_CLOSED"
            try:
                self.study.record_runtime_failure(
                    stage="OBSERVATION",
                    now=now,
                    signal_session=None,
                    reason="STUDY_COLLECTION_FAILED",
                )
            except (SQLAlchemyError, ValueError, RuntimeError):
                _LOGGER.error("Cancellation study failure receipt unavailable; coverage unknown.")
        finally:
            missing = tuple(
                cursor.plan.id
                for cursor in selected
                if view is None
                or cursor.plan.id not in view.observed_ids
                and cursor.plan.id not in view.raw_plan_ids.values()
            )
            if missing:
                self.last_study_status = "INCOMPLETE"
                # A failed durable gap write must remain observable to the caller;
                # it must not be converted into a successful research observation.
                try:
                    self.study.record_gap(plan_ids=missing, now=now, reason="EVIDENCE_UNAVAILABLE")
                except (SQLAlchemyError, ValueError, RuntimeError):
                    self.last_study_status = "GAP_WRITE_FAILED"
                    _LOGGER.error("Cancellation study gap persistence failed; coverage unknown.")
        return result


_ENROLLMENT_SQL = """
SELECT plan.id, plan.decision_hash, plan.quantity, plan.entry_trigger,
       plan.maximum_entry, plan.initial_stop, plan.valid_from, plan.expires_at,
       plan.published_at, plan.decision_snapshot, plan.state, plan.planned_risk,
       plan.maximum_notional, instrument.id AS instrument_id, instrument.symbol,
       signal.signal_session, signal.setup_key AS signal_setup_key,
       signal.decision_hash AS signal_decision_hash,
       signal.decision_snapshot AS signal_decision_snapshot,
       evaluation.id AS evaluation_id, evaluation.status AS evaluation_status,
       evaluation.decision_hash AS evaluation_decision_hash,
       evaluation.decision_snapshot AS evaluation_decision_snapshot
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
JOIN strategy_evaluations evaluation
  ON evaluation.decision_hash = signal.decision_hash
 AND evaluation.instrument_id = signal.instrument_id
 AND evaluation.strategy_version_id = signal.strategy_version_id
 AND evaluation.signal_session = signal.signal_session
WHERE plan.state = 'PUBLISHED_NO_SUBMISSION'
  AND plan.published_at >= :enabled AND plan.published_at <= :now
  AND plan.valid_from > :now AND signal.signal_session = :signal_session
  AND plan.decision_snapshot->>'strategy_id' = :strategy_id
  AND plan.decision_snapshot->>'strategy_version' = :strategy_version
ORDER BY (signal.decision_snapshot->'portfolio_selection'->>'selection_rank')::integer,
         plan.id
"""


class CancellationStudyPlanner:
    """Freeze once from the existing verified calendar response; enroll fresh plans."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.repository = PostgresCancellationStudyRepository(factory)

    def close(self) -> None:
        bind = self.factory.kw.get("bind")
        if isinstance(bind, Engine):
            bind.dispose()

    def record_failure(self, *, stage: str, now: datetime, signal_session: date | None) -> None:
        try:
            self.repository.record_runtime_failure(
                stage=stage,
                now=now,
                signal_session=signal_session,
                reason="STUDY_PLANNING_EVIDENCE_UNAVAILABLE",
            )
        except (SQLAlchemyError, ValueError, RuntimeError):
            _LOGGER.error("Cancellation study failure receipt unavailable; coverage unknown.")

    def calendar_received(
        self, *, sessions: tuple[MarketSession, ...], now: datetime, release: StrategyRelease
    ) -> None:
        # W-45: bound to the live release. One window is frozen automatically
        # per strategy version; another version's (closed) study never blocks it.
        existing = self.repository.active_manifest(
            strategy_id=release.strategy_id, strategy_version=release.version
        )
        if existing is not None:
            return
        expected = tuple(item for item in sessions if item.close_at > now)[:15]
        if len(expected) != 15 or any(
            item.source != "alpaca" or item.calendar_version != "alpaca-v2" for item in expected
        ):
            raise ValueError("Study requires 15 verified prospective exchange sessions.")
        if tuple(item.session_date for item in expected) != tuple(
            sorted({item.session_date for item in expected})
        ):
            raise ValueError("Study calendar must be unique and ordered.")
        with self.factory.begin() as session:
            _store_sessions(session, expected, now)
        self.repository.freeze_manifest(
            CancellationStudyManifest(
                id=study_window_id(release.strategy_id, release.version, expected[0].session_date),
                frozen_at=now,
                strategy_id=release.strategy_id,
                strategy_version=release.version,
                expected_sessions=tuple(item.session_date for item in expected),
                market_calendar_hash=hashlib.sha256(
                    shadow_canonical_json(tuple(asdict(item) for item in expected)).encode()
                ).hexdigest(),
                planning_policy_hash=PRODUCTION_PLANNING_POLICY_HASH,
                minimum_pairs=MINIMUM_PAIRS_PER_WINDOW,
            )
        )

    def _notice(
        self, *, signal_session: date, now: datetime, release: StrategyRelease, reason: str
    ) -> None:
        self.repository.record_runtime_failure(
            stage=f"{SKIPPED_STAGE_PREFIX}{release.version}",
            now=now,
            signal_session=signal_session,
            reason=reason,
            once_key=(
                f"notice:{release.strategy_id}:{release.version}:"
                f"{signal_session.isoformat()}:{reason}"
            ),
        )

    def enroll_published_session(
        self, *, signal_session: date, now: datetime, release: StrategyRelease
    ) -> int:
        # Import the single domain sizing implementation, not a second production
        # planner or a plan with a relabeled equity value.
        from swing_trading_assistant.strategy.cancellation_study import study_reference_plan

        manifest = self.repository.active_manifest(
            strategy_id=release.strategy_id, strategy_version=release.version
        )
        if manifest is None:
            # The calendar step freezes the live version's window; until it has,
            # say so once per session instead of returning 0 silently.
            self._notice(
                signal_session=signal_session,
                now=now,
                release=release,
                reason=NO_MANIFEST_FOR_LIVE_VERSION,
            )
            return 0
        reason: str | None = None
        if (manifest.strategy_id, manifest.strategy_version) != (
            release.strategy_id,
            release.version,
        ):
            reason = MANIFEST_VERSION_MISMATCH
        elif signal_session < manifest.window_start:
            reason = SESSION_BEFORE_WINDOW
        elif signal_session not in manifest.expected_sessions:
            reason = SESSION_AFTER_WINDOW
        if reason is not None:
            self._notice(signal_session=signal_session, now=now, release=release, reason=reason)
            return 0
        count = 0
        enrollments: list[tuple[tuple[CancellationStudyPlan, ...], UUID, UUID]] = []
        exclusions: list[tuple[UUID, str]] = []
        with self.factory() as session:
            rows = (
                session.execute(
                    text(_ENROLLMENT_SQL),
                    {
                        "enabled": manifest.frozen_at,
                        "now": now,
                        "signal_session": signal_session,
                        "strategy_id": release.strategy_id,
                        "strategy_version": release.version,
                    },
                )
                .mappings()
                .all()
            )
            for row in rows:
                production = _hydrate_paper_trade_plan(row)
                try:
                    reference = study_reference_plan(production)
                except StudyReferenceExcluded as excluded:
                    # Counted by reason in the window's report; never a silent
                    # drop and never a failure of the whole session.
                    exclusions.append((row["id"], excluded.reason))
                    continue
                policy = _portfolio_policy_evidence_from_row(session, row=row, plan=production)
                rank = int(row["signal_decision_snapshot"]["portfolio_selection"]["selection_rank"])
                paired = tuple(
                    CancellationStudyPlan(
                        id=uuid5(manifest.id, f"{row['id']}:{cohort.value}"),
                        program=manifest,
                        cohort=cohort,
                        signal_session=signal_session,
                        paper_plan=reference,
                        source_evaluation_id=row["evaluation_id"],
                        source_evaluation_hash=row["evaluation_decision_hash"],
                        portfolio_policy_evidence=policy,
                        selection_rank=rank,
                    )
                    for cohort in ShadowCohort
                )
                enrollments.append((paired, row["id"], row["instrument_id"]))
        for production_id, excluded_reason in exclusions:
            self.repository.record_runtime_failure(
                stage=f"{EXCLUSION_STAGE_PREFIX}{manifest.id}",
                now=now,
                signal_session=signal_session,
                reason=excluded_reason,
                once_key=f"exclusion:{manifest.id}:{production_id}:{excluded_reason}",
            )
        # Close the source read transaction before entering the independently
        # atomic enrollment transaction, which revalidates publication and state.
        for paired, production_id, instrument_id in enrollments:
            count += int(
                self.repository.enroll_pair(
                    baseline=paired[0],
                    challenger=paired[1],
                    production_plan_id=production_id,
                    instrument_id=instrument_id,
                    enrolled_at=now,
                )
            )
        return count
