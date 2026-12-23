"""Atomic PostgreSQL persistence for Champion ingestion, decisions, plans, and audits."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.deployed_revision import deployed_revision
from swing_trading_assistant.evaluation_only import (
    ENTRY_AUTHORITY_DISABLED,
    EVALUATION_ONLY_STATUSES,
    RELEASE_TABLE_EVIDENCE,
    RELEASE_TABLE_PUBLICATION,
    SETUP_QUALIFIED_STATUSES,
    SourceIdentity,
    evaluation_only_effective,
)
from swing_trading_assistant.ingestion import MarketSession, NormalizedDailyBar
from swing_trading_assistant.paper_universe import (
    EligibleDynamicCandidate,
    PaperResearchUniverse,
    build_evidence_snapshot,
    build_paper_research_universe,
    paper_universe_policy,
)
from swing_trading_assistant.persistence import evaluation_cut, split_reference
from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    _portfolio_commitment_from_session,
    entry_portfolio_policy_reasons,
)
from swing_trading_assistant.plan_only_state import (
    CHAMPION_OUTPUT_INCOMPLETE,
    CHAMPION_OUTPUT_LATER_CONFLICT,
    CHAMPION_OUTPUT_VERIFIED,
    PlanOnlyRuntimeState,
)
from swing_trading_assistant.planning.champion import (
    PaperTradePlan,
    lifecycle_snapshot,
    plan_snapshot,
)
from swing_trading_assistant.portfolio_policy import (
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    HoldingsPolicyDecision,
    PortfolioPolicyEvidence,
    SectorPolicyAdmissionDelta,
)
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.sector_classification import (
    SECTOR_CLASSIFICATION_POLICY,
    SPDR_HOLDINGS_BASE_URL,
    SectorClassification,
    SectorHoldingsFetch,
    SectorHoldingsFile,
    classify_universe_members,
)
from swing_trading_assistant.shadow_outcome_states import (
    MATURATION_CRITERION,
    MATURED,
    MISSING_HORIZON_BAR,
    PASS_KINDS,
    REGISTERED_ADJUSTMENT_BASIS,
    UNAVAILABLE,
    BarVersion,
    PostRefreshEvidence,
    SplitLookupEvidence,
    close_revision_count,
    decide_state,
    first_stored_dates,
    missing_horizon_bar_terminal,
    new_york_date,
    required_coverage_through,
    required_retrieval_from,
    signal_bar_lineage,
)
from swing_trading_assistant.shadow_outcomes import (
    SHADOW_OUTCOME_HORIZONS,
    calculate_shadow_outcome,
)
from swing_trading_assistant.strategy.champion_v1 import (
    PARAMETER_SCHEMA_VERSION,
    DailyBar,
    Evaluation,
    Regime,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE, StrategyRelease
from swing_trading_assistant.universe_discovery import UniverseDiscoverySummary
from swing_trading_assistant.universe_enrichment import (
    UniverseEnrichmentWorkItem,
    UniverseNominationAssessment,
    UniverseNominationProfileUnavailable,
)

_LOGGER = logging.getLogger(__name__)

# Backward-compatible names for persisted baseline fixtures and diagnostics.
STRATEGY_ID = BASELINE_RELEASE.strategy_id
STRATEGY_VERSION = BASELINE_RELEASE.version
PARAMETER_HASH = BASELINE_RELEASE.parameter_hash
CODE_HASH = BASELINE_RELEASE.code_hash

NAMESPACE = uuid.UUID("06d27229-0cf0-4fd0-8b02-04482d849c76")
PRICE_STORAGE_QUANTUM = Decimal("0.00000001")
VOLUME_STORAGE_QUANTUM = Decimal("0.0001")
# The only instrument type the Paper worker executes (CANDIDATE_ACTIVE_INSTRUMENTS_SQL).
EXECUTABLE_ASSET_TYPE = "EQUITY_OR_ETF"
# One append-only row per signal session freezing the holdings-dependent decision.
HOLDINGS_POLICY_FROZEN = "CHAMPION_HOLDINGS_POLICY_FROZEN"
# One append-only row per signal session: legacy-vs-sector admission delta.
SECTOR_POLICY_DELTA_RECORDED = "CHAMPION_SECTOR_POLICY_DELTA_RECORDED"


@dataclass(frozen=True, slots=True)
class PersistedOutcome:
    evaluation_id: uuid.UUID
    signal_id: uuid.UUID | None
    trade_plan_id: uuid.UUID | None
    created_evaluation: bool
    created_plan: bool
    quarantined: bool = False
    # Published, but its instrument type is not one the Paper worker executes.
    plan_not_executable: bool = False


@dataclass(frozen=True, slots=True)
class BarStoreResult:
    conflict_session: str | None = None
    revised_sessions: tuple[str, ...] = ()


class PostgresChampionRepository:
    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        release: StrategyRelease = BASELINE_RELEASE,
    ) -> None:
        self._factory = factory
        self._release = release

    @property
    def release(self) -> StrategyRelease:
        return self._release

    def _planner_release_key(self) -> str:
        return _hash_json({
            "strategy_id": self._release.strategy_id, "version": self._release.version,
            "parameter_hash": self._release.parameter_hash, "code_hash": self._release.code_hash,
        })

    def get_plan_only_runtime_state(self) -> PlanOnlyRuntimeState | None:
        with self._factory() as session:
            row = session.execute(text("""
                SELECT outcome, updated_at, retry_after, signal_session,
                       nomination_coverage_complete
                FROM planner_runtime_state WHERE release_key = :key
            """), {"key": self._planner_release_key()}).mappings().one_or_none()
            return None if row is None else PlanOnlyRuntimeState(**row)

    def persist_plan_only_runtime_state(self, *, state: PlanOnlyRuntimeState) -> None:
        with self._factory.begin() as session:
            updated = session.execute(text("""
                INSERT INTO planner_runtime_state
                  (release_key, outcome, updated_at, retry_after, signal_session,
                   nomination_coverage_complete)
                VALUES (:key, :outcome, :updated_at, :retry_after, :signal_session,
                        :nomination_coverage_complete)
                ON CONFLICT (release_key) DO UPDATE SET
                  outcome = EXCLUDED.outcome, updated_at = EXCLUDED.updated_at,
                  retry_after = EXCLUDED.retry_after, signal_session = EXCLUDED.signal_session,
                  nomination_coverage_complete = EXCLUDED.nomination_coverage_complete
                WHERE planner_runtime_state.updated_at <= EXCLUDED.updated_at
                RETURNING release_key
            """), {"key": self._planner_release_key(), **asdict(state)}).scalar_one_or_none()
            if updated is None:
                raise ValueError("Planner task state cannot move backward in time.")

    def record_plan_only_cut_started(self, *, signal_session: date, started_at: datetime) -> None:
        """W-19 (0048): the first cycle doing cut work for ``signal_session``.

        Idempotent per session: a retry or a later cycle of the same cut keeps the
        first start. Requires the task-state row, which every cut cycle reserves first.
        """
        with self._factory.begin() as session:
            session.execute(text("""
                UPDATE planner_runtime_state
                SET last_cut_signal_session = CAST(:signal_session AS date),
                    last_cut_started_at = CAST(:started_at AS timestamptz),
                    last_cut_finished_at = NULL
                WHERE release_key = :key
                  AND last_cut_signal_session IS DISTINCT FROM CAST(:signal_session AS date)
            """), {"key": self._planner_release_key(), "signal_session": signal_session,
                   "started_at": started_at})

    def record_plan_only_cut_finished(
        self, *, signal_session: date, finished_at: datetime,
    ) -> None:
        """W-19 (0048): the cycle that recorded this session's Champion output ended."""
        with self._factory.begin() as session:
            session.execute(text("""
                UPDATE planner_runtime_state
                SET last_cut_finished_at = greatest(
                    CAST(:finished_at AS timestamptz), last_cut_started_at)
                WHERE release_key = :key
                  AND last_cut_signal_session = CAST(:signal_session AS date)
                  AND last_cut_finished_at IS NULL
            """), {"key": self._planner_release_key(), "signal_session": signal_session,
                   "finished_at": finished_at})

    def get_plan_only_cut_times(self) -> tuple[date, datetime, datetime | None] | None:
        """(signal session, started_at, finished_at) of the last cut, or None."""
        with self._factory() as session:
            row = session.execute(text("""
                SELECT last_cut_signal_session, last_cut_started_at, last_cut_finished_at
                FROM planner_runtime_state WHERE release_key = :key
            """), {"key": self._planner_release_key()}).one_or_none()
        if row is None or row[0] is None:
            return None
        return row[0], row[1], row[2]

    def _shadow_planning_entity(self, signal_session: date) -> uuid.UUID:
        """Durable Shadow planning scope (attempts, completion, close) of one session.

        W-47 Part B (19.9.3): from ``EVALUATION_ONLY_EFFECTIVE_SESSION`` on, the scope is
        the full five-field source identity, so one identity's attempts or completion never
        satisfy another's. Transition: the switch is keyed on the signal session, so a
        session in flight when Part B is deployed (signal session before the switch) keeps
        its original four-field scope and its attempt count is never reset.
        """
        if evaluation_only_effective(signal_session):
            identity = SourceIdentity.for_release(self._release, signal_session)
            return _id(f"shadow-planning-session:{identity.key}:{signal_session}")
        return _id(f"shadow-planning-session:{self._planner_release_key()}:{signal_session}")

    def shadow_planning_progress(self, *, signal_session: date) -> tuple[int, str | None]:
        """Durable Shadow planning attempts for this release and signal session.

        Returns (attempts started, outcome) where outcome is COMPLETE, FAILED_CLOSED
        or None. Reads only append-only audit rows (PS-075 retry bound).
        """
        with self._factory() as session:
            rows = session.execute(text("""
                SELECT action, count(*) AS events FROM audit_events
                WHERE entity_type = 'planner_shadow_session' AND entity_id = :entity
                GROUP BY action
            """), {"entity": self._shadow_planning_entity(signal_session)}).mappings().all()
        counts = {row["action"]: int(row["events"]) for row in rows}
        outcome = (
            "COMPLETE" if counts.get("SHADOW_PLANNING_SESSION_COMPLETED")
            else "FAILED_CLOSED" if counts.get("SHADOW_PLANNING_SESSION_CLOSED")
            else None
        )
        return counts.get("SHADOW_PLANNING_ATTEMPT_STARTED", 0), outcome

    def record_shadow_planning_event(
        self, *, signal_session: date, event: str, attempt: int, reason: str | None,
        occurred_at: datetime,
    ) -> None:
        """Append one Shadow planning attempt, completion or close (never updated)."""
        actions = {
            "STARTED": "SHADOW_PLANNING_ATTEMPT_STARTED",
            "COMPLETED": "SHADOW_PLANNING_SESSION_COMPLETED",
            "CLOSED": "SHADOW_PLANNING_SESSION_CLOSED",
        }
        if event not in actions or attempt < 0 or occurred_at.tzinfo is None:
            raise ValueError("Invalid Shadow planning event.")
        entity = self._shadow_planning_entity(signal_session)
        with self._factory.begin() as session:
            _append_audit(
                session, action=actions[event], entity_type="planner_shadow_session",
                entity_id=entity,
                idempotency_key=(
                    f"shadow-planning:{entity}:{event}:{attempt if event == 'STARTED' else 0}"
                ),
                data={
                    "strategy_id": self._release.strategy_id,
                    "strategy_version": self._release.version,
                    "signal_session": signal_session.isoformat(),
                    "attempt": attempt, "reason": reason,
                },
                occurred_at=occurred_at,
            )

    def persist_activation_calendar(
        self, *, sessions: tuple[MarketSession, MarketSession], recorded_at: datetime,
    ) -> None:
        """Store the actual provider calendar even when daily planning is already complete."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("Calendar recorded_at must be timezone-aware.")
        if len(sessions) != 2 or sessions[0].session_date >= sessions[1].session_date:
            raise ValueError("Two ordered canonical activation sessions are required.")
        with self._factory.begin() as session:
            _store_sessions(session, sessions, recorded_at.astimezone(UTC))

    def persist_calendar_coverage(
        self, *, sessions: tuple[MarketSession, ...], requested_start: date,
        requested_end: date, recorded_at: datetime,
    ) -> None:
        """Retain one bounded current-week receipt from the existing complete calendar call."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("Calendar recorded_at must be timezone-aware")
        today = recorded_at.astimezone(ZoneInfo("America/New_York")).date()
        monday = today - timedelta(days=today.weekday())
        sunday = monday + timedelta(days=6)
        if requested_start > monday or requested_end < sunday:
            return
        week = tuple(item for item in sessions if monday <= item.session_date <= sunday)
        if not week or any(item.source != "alpaca" or item.calendar_version != "alpaca-v2"
                           for item in week):
            raise ValueError("Calendar receipt lacks attributable weekly sessions")
        data: dict[str, object] = {
            "requested_start": monday.isoformat(), "requested_end": sunday.isoformat(),
            "provider_requested_start": requested_start.isoformat(),
            "provider_requested_end": requested_end.isoformat(),
            "complete": True, "source": "alpaca", "calendar_version": "alpaca-v2",
            "sessions": [{"session_date": item.session_date.isoformat(),
                          "open_at": item.open_at.isoformat(),
                          "close_at": item.close_at.isoformat()}
                         for item in week],
        }
        digest = hashlib.sha256(_json(data).encode()).hexdigest()
        with self._factory.begin() as session:
            _store_sessions(session, week, recorded_at.astimezone(UTC))
            _append_audit(session, action="MARKET_CALENDAR_RANGE_CAPTURED",
                          entity_type="market_calendar", entity_id=_id(f"calendar:{digest}"),
                          idempotency_key=f"market-calendar-range:{digest}", data=data,
                          occurred_at=recorded_at.astimezone(UTC))

    def persist_future_calendar(
        self, *, sessions: tuple[MarketSession, ...], recorded_at: datetime,
    ) -> None:
        """Store the provider's upcoming sessions so Shadow can freeze its future calendar."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("Calendar recorded_at must be timezone-aware")
        future = tuple(item for item in sessions if item.open_at > recorded_at)
        if any(item.source != "alpaca" or item.calendar_version != "alpaca-v2"
               for item in future):
            raise ValueError("Future calendar lacks attributable sessions")
        if not future:
            return
        with self._factory.begin() as session:
            _store_sessions(session, future, recorded_at.astimezone(UTC))

    def holdings_policy_decision(
        self,
        *,
        signal_session: date,
        held_symbols: frozenset[str],
        candidates: tuple[tuple[PaperTradePlan, PortfolioPolicyEvidence], ...],
        recorded_at: datetime,
        candidate_sectors: Mapping[str, str | None] | None = None,
    ) -> HoldingsPolicyDecision:
        """Apply the ENTRY claim's portfolio rules against ACTIVE holdings, once per session.

        ``candidate_sectors`` (sector-policy sessions only) are the canonical
        sectors each candidate's plan will freeze; the claim applies the same
        sector rule with them, so a plan the claim would block is not published.

        The first call for a signal session evaluates every selected candidate
        with ``entry_portfolio_policy_reasons`` (the function the claim and the
        candidate gate use) against the hash-verified ACTIVE commitment, and
        records the held set and the per-symbol rule codes as one append-only
        audit row. Every later call for that session (a recompute after a
        partial crash, possibly after holdings changed intraday) returns that
        frozen record, so evaluation snapshots and decision hashes reproduce
        exactly and never conflict. An incomplete commitment blocks nothing:
        the claim gate still decides at entry time, as before.
        """
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        release = self._release
        key = (
            "champion-holdings-policy:"
            f"{release.strategy_id}:{release.version}:{signal_session.isoformat()}"
        )
        normalized_held = frozenset(symbol.strip().upper() for symbol in held_symbols)
        with self._factory.begin() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
            )
            stored = session.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE idempotency_key = :key AND action = :action"
                ),
                {"key": key, "action": HOLDINGS_POLICY_FROZEN},
            ).scalar_one_or_none()
            if stored is None:
                stored = _holdings_policy_record(
                    session,
                    signal_session=signal_session,
                    held_symbols=normalized_held,
                    candidates=candidates,
                    candidate_sectors=candidate_sectors,
                )
                _append_audit(
                    session,
                    action=HOLDINGS_POLICY_FROZEN,
                    entity_type="champion_signal_session",
                    entity_id=_id(key),
                    idempotency_key=key,
                    data=stored,
                    occurred_at=recorded_at.astimezone(UTC),
                )
        return _holdings_policy_decision_from_record(
            stored, held_symbols=normalized_held, candidates=candidates,
        )

    def sector_classification_for_session(
        self, *, signal_session: date
    ) -> dict[str, SectorClassification] | None:
        """The session's frozen classification, or None before it was recorded."""
        with self._factory() as session:
            return _load_sector_classification(session, signal_session=signal_session)

    def persist_sector_classification(
        self,
        *,
        signal_session: date,
        members: tuple[tuple[str, str], ...],
        fetch: SectorHoldingsFetch,
        recorded_at: datetime,
    ) -> dict[str, SectorClassification]:
        """Archive the fetched files and freeze the session's classification once.

        The first call for a signal session archives each verified file (raw
        bytes, sha256, fetch date) and classifies every member against it; a
        member already CLASSIFIED in an earlier session keeps that result when
        any file is missing, every other member is UNKNOWN. Later calls return
        the frozen result unchanged (a recompute reproduces identical decisions).
        """
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        now = recorded_at.astimezone(UTC)
        symbols = tuple(symbol for symbol, _ in members)
        key = f"sector-classification:{signal_session.isoformat()}"
        with self._factory.begin() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
            )
            existing = _load_sector_classification(session, signal_session=signal_session)
            if existing is not None:
                if set(existing) != set(symbols):
                    raise ValueError("Frozen sector classification covers other members.")
                return existing
            files_evidence: dict[str, dict[str, object]] = {}
            for item in fetch.files:
                files_evidence[item.etf] = {
                    "file_id": str(_archive_holdings_file(session, item, now)),
                    "sha256": item.sha256,
                    "fetch_date": item.fetch_date.isoformat(),
                    "source_url": item.source_url,
                }
            previous_rows = session.execute(text("""
                SELECT DISTINCT ON (symbol) *
                FROM sector_classifications
                WHERE signal_session < :signal_session AND symbol = ANY(:symbols)
                ORDER BY symbol, signal_session DESC
            """), {"signal_session": signal_session, "symbols": list(symbols)}).mappings().all()
            previous = {
                str(row["symbol"]): _sector_classification_from_row(row)
                for row in previous_rows
            }
            classified = classify_universe_members(
                members, signal_session=signal_session, fetch=fetch, previous=previous,
            )
            failures = [
                {"etf": item.etf, "source_url": item.source_url, "reason": item.reason,
                 "observed_at": item.observed_at.isoformat()}
                for item in fetch.failures
            ]
            evidence = {
                "signal_session": signal_session.isoformat(),
                "policy_version": SECTOR_CLASSIFICATION_POLICY,
                "complete": fetch.complete,
                "files": files_evidence,
                "failures": failures,
                "classifications": [item.snapshot() | {"symbol": item.symbol}
                                    for item in classified],
            }
            run_id = _id(key)
            session.execute(text("""
                INSERT INTO sector_classification_runs
                  (id, signal_session, policy_version, complete, files, failures,
                   member_count, snapshot_hash, created_at)
                VALUES (:id, :signal_session, :policy_version, :complete,
                        CAST(:files AS jsonb), CAST(:failures AS jsonb), :member_count,
                        :snapshot_hash, :created_at)
            """), {
                "id": run_id, "signal_session": signal_session,
                "policy_version": SECTOR_CLASSIFICATION_POLICY,
                "complete": fetch.complete, "files": _json(files_evidence),
                "failures": _json(failures), "member_count": len(classified),
                "snapshot_hash": _hash_json(evidence), "created_at": now,
            })
            for member in classified:
                session.execute(text("""
                    INSERT INTO sector_classifications
                      (id, run_id, signal_session, symbol, legacy_bucket, canonical_sector,
                       status, source_sha256, fetch_date, classified_session,
                       conflict_sectors)
                    VALUES (:id, :run_id, :signal_session, :symbol, :legacy_bucket,
                            :canonical_sector, :status, :source_sha256, :fetch_date,
                            :classified_session, CAST(:conflict_sectors AS jsonb))
                """), {
                    "id": _id(f"{key}:{member.symbol}"), "run_id": run_id,
                    "signal_session": signal_session, "symbol": member.symbol,
                    "legacy_bucket": member.legacy_bucket,
                    "canonical_sector": member.canonical_sector, "status": member.status,
                    "source_sha256": member.source_sha256, "fetch_date": member.fetch_date,
                    "classified_session": member.classified_session,
                    "conflict_sectors": _json(list(member.conflict_sectors)),
                })
        return {member.symbol: member for member in classified}

    def record_sector_policy_delta(
        self,
        *,
        signal_session: date,
        delta: SectorPolicyAdmissionDelta,
        active: bool,
        recorded_at: datetime,
    ) -> None:
        """Append the session's legacy-vs-sector admission delta once (measurement)."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        release = self._release
        key = (
            "sector-policy-delta:"
            f"{release.strategy_id}:{release.version}:{signal_session.isoformat()}"
        )
        with self._factory.begin() as session:
            _append_audit(
                session,
                action=SECTOR_POLICY_DELTA_RECORDED,
                entity_type="champion_signal_session",
                entity_id=_id(key),
                idempotency_key=key,
                data={
                    "signal_session": signal_session.isoformat(),
                    "policy_version": SECTOR_CLASSIFICATION_POLICY,
                    "sector_policy_active": active,
                    **delta.snapshot(),
                },
                occurred_at=recorded_at.astimezone(UTC),
            )

    def active_champion_plan_symbols(self) -> frozenset[str]:
        """Symbols that already hold an ACTIVE Champion Paper plan."""
        with self._factory() as session:
            rows: Sequence[object] = session.execute(text("""
                SELECT DISTINCT instrument.symbol
                FROM trade_plans plan
                JOIN signals signal ON signal.id = plan.signal_id
                JOIN instruments instrument ON instrument.id = signal.instrument_id
                WHERE plan.portfolio = 'CHAMPION_PAPER' AND plan.state = 'ACTIVE'
            """)).scalars().all()
        return frozenset(str(symbol).strip().upper() for symbol in rows)

    def has_processed_signal_session(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> bool:
        """Require attributable, unquarantined output, not merely existing rows."""
        return self.champion_output_status(
            signal_session=signal_session, symbols=symbols,
        ) == CHAMPION_OUTPUT_VERIFIED

    def champion_output_status(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> str:
        """Classify the durable Champion output of one population (plan_only_state).

        A conflict audit counts as post-publication only when every one of them
        is strictly later than the newest evaluation row of the population: the
        whole population was then durable and verifiable before any recompute
        met revised inputs. A partial crash whose recompute inserts missing rows
        and conflicts in the same cycle never qualifies.
        """
        return self._output_status(
            signal_session=signal_session, symbols=symbols, state=_planner_evaluation_state,
        )

    def _output_status(
        self, *, signal_session: date, symbols: tuple[str, ...], state: Any,
    ) -> str:
        expected = {symbol.strip().upper() for symbol in symbols}
        if not expected or any(not symbol for symbol in expected):
            raise ValueError("At least one non-empty symbol is required.")
        with self._factory() as session:
            rows = session.execute(
                    text(
                        """
                        SELECT instrument.symbol, instrument.id AS instrument_id,
                               evaluation.input_hash, evaluation.decision_hash,
                               evaluation.decision_snapshot, evaluation.status,
                               evaluation.created_at, strategy.parameter_hash, strategy.code_hash
                        FROM strategy_evaluations AS evaluation
                        JOIN instruments AS instrument
                          ON instrument.id = evaluation.instrument_id
                        JOIN strategy_versions AS strategy
                          ON strategy.id = evaluation.strategy_version_id
                        WHERE evaluation.signal_session = :signal_session
                          AND strategy.strategy_id = :strategy_id
                          AND strategy.version = :strategy_version
                          AND instrument.symbol = ANY(:symbols)
                        """
                    ),
                    {
                        "signal_session": signal_session,
                        "strategy_id": self._release.strategy_id,
                        "strategy_version": self._release.version,
                        "symbols": list(expected),
                    },
                ).mappings().all()
            if {row["symbol"] for row in rows} != expected or len(rows) != len(expected):
                return CHAMPION_OUTPUT_INCOMPLETE
            published_at = max(row["created_at"] for row in rows)
            later_conflict = False
            for row in rows:
                usable, later = state(
                    session, row=dict(row), signal_session=signal_session,
                    release=self._release, published_at=published_at,
                )
                if not usable:
                    return CHAMPION_OUTPUT_INCOMPLETE
                later_conflict = later_conflict or later
            return CHAMPION_OUTPUT_LATER_CONFLICT if later_conflict else CHAMPION_OUTPUT_VERIFIED

    def evaluation_only_output_status(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> str:
        """W-47 Part B: classify a durable evaluation-only population (sibling verifier).

        Same rules as ``champion_output_status`` with ``_evaluation_only_output_state``,
        which accepts only ENTRY_AUTHORITY_DISABLED and REJECTED. A population written in
        the other mode, or partly so, is never VERIFIED here.
        """
        return self._output_status(
            signal_session=signal_session, symbols=symbols,
            state=_evaluation_only_output_state,
        )

    def has_processed_discovery(self, *, signal_session: date, discovery_version: str) -> bool:
        if not discovery_version.strip():
            raise ValueError("A discovery version is required.")
        with self._factory() as session:
            return bool(
                session.execute(
                    text(
                        """
                        SELECT EXISTS (
                          SELECT 1 FROM universe_discovery_runs
                          WHERE signal_session = :signal_session
                            AND discovery_version = :discovery_version
                            AND complete = true
                        )
                        """
                    ),
                    {
                        "signal_session": signal_session,
                        "discovery_version": discovery_version,
                    },
                ).scalar_one()
            )

    def persist_discovery(
        self,
        *,
        summary: UniverseDiscoverySummary,
        provider_response: MassiveFullMarketSnapshotResponse,
        recorded_at: datetime,
    ) -> bool:
        """Persist one complete, immutable, explicitly non-executable scan."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        if summary.executable:
            raise ValueError("Universe discovery cannot carry execution authority.")
        if (
            summary.source_status != provider_response.status
            or tuple(provider_response.raw_payload.get("tickers", ())) != provider_response.results
            or summary.source_content_hash != _hash_json(provider_response.results)
            or summary.source_count != len(provider_response.results)
        ):
            raise ValueError("Universe discovery source identity is inconsistent.")
        if len(summary.nominations) > summary.eligible_before_limit:
            raise ValueError("Universe discovery counts are inconsistent.")
        if not summary.nominations:
            # A complete run with no nominations would release a core-only universe.
            raise ValueError("Universe discovery without nominations cannot be complete.")

        now = recorded_at.astimezone(UTC)
        payload_envelope = {
            "request": {"include_otc": False},
            "response": provider_response.raw_payload,
        }
        payload_hash = _hash_json(payload_envelope)
        payload_id = _id(f"raw:massive:{payload_hash}")
        run_id = _id(f"universe-discovery:{summary.discovery_version}:{summary.signal_session}")
        with self._factory.begin() as session:
            session.execute(
                text(
                    """
                    INSERT INTO raw_provider_payloads
                      (id, provider, endpoint, content_hash, retrieved_at, payload)
                    VALUES (:id, 'massive',
                            '/v2/snapshot/locale/us/markets/stocks/tickers',
                            :content_hash, :retrieved_at, CAST(:payload AS jsonb))
                    ON CONFLICT (provider, content_hash) DO NOTHING
                    """
                ),
                {
                    "id": payload_id,
                    "content_hash": payload_hash,
                    "retrieved_at": now,
                    "payload": _json(payload_envelope),
                },
            )
            existing = (
                session.execute(
                    text(
                        """
                    SELECT run.source_content_hash, run.nomination_count,
                           count(nomination.id) AS persisted_nominations
                    FROM universe_discovery_runs AS run
                    LEFT JOIN universe_nominations AS nomination
                      ON nomination.discovery_run_id = run.id
                    WHERE run.id = :id
                    GROUP BY run.source_content_hash, run.nomination_count
                    """
                    ),
                    {"id": run_id},
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                matches = bool(
                    existing["source_content_hash"] == summary.source_content_hash
                    and existing["nomination_count"] == len(summary.nominations)
                    and existing["persisted_nominations"] == len(summary.nominations)
                )
                if not matches:
                    _append_audit(
                        session,
                        action="UNIVERSE_DISCOVERY_CONFLICT_QUARANTINED",
                        entity_type="universe_discovery_run",
                        entity_id=run_id,
                        idempotency_key=(
                            "universe-discovery-conflict:"
                            f"{summary.discovery_version}:{summary.signal_session}:"
                            f"{summary.source_content_hash}"
                        ),
                        data={
                            "incoming_source_content_hash": summary.source_content_hash,
                            "incoming_nomination_count": len(summary.nominations),
                            "executable": False,
                        },
                        occurred_at=now,
                    )
                return matches

            session.execute(
                text(
                    """
                    INSERT INTO universe_discovery_runs
                      (id, discovery_version, signal_session, source, source_status,
                       source_count, eligible_before_limit, nomination_count,
                       exclusion_counts, source_content_hash, source_payload_id,
                       complete, created_at)
                    VALUES
                      (:id, :discovery_version, :signal_session,
                       'MASSIVE_FULL_MARKET_SNAPSHOT', :source_status, :source_count,
                       :eligible_before_limit, :nomination_count,
                       CAST(:exclusion_counts AS jsonb), :source_content_hash,
                       :source_payload_id, true, :created_at)
                    """
                ),
                {
                    "id": run_id,
                    "discovery_version": summary.discovery_version,
                    "signal_session": summary.signal_session,
                    "source_status": summary.source_status,
                    "source_count": summary.source_count,
                    "eligible_before_limit": summary.eligible_before_limit,
                    "nomination_count": len(summary.nominations),
                    "exclusion_counts": _json(dict(summary.exclusion_counts)),
                    "source_content_hash": summary.source_content_hash,
                    "source_payload_id": payload_id,
                    "created_at": now,
                },
            )
            for nomination in summary.nominations:
                session.execute(
                    text(
                        """
                        INSERT INTO universe_nominations
                          (id, discovery_run_id, symbol, liquidity_rank, close,
                           volume, dollar_volume, status, created_at)
                        VALUES
                          (:id, :run_id, :symbol, :liquidity_rank, :close,
                           :volume, :dollar_volume, :status, :created_at)
                        """
                    ),
                    {
                        "id": _id(
                            "universe-nomination:"
                            f"{summary.discovery_version}:{summary.signal_session}:"
                            f"{nomination.symbol}"
                        ),
                        "run_id": run_id,
                        "symbol": nomination.symbol,
                        "liquidity_rank": nomination.liquidity_rank,
                        "close": nomination.close,
                        "volume": nomination.volume,
                        "dollar_volume": nomination.dollar_volume,
                        "status": nomination.status,
                        "created_at": now,
                    },
                )
            _append_audit(
                session,
                action="UNIVERSE_DISCOVERY_COMPLETED",
                entity_type="universe_discovery_run",
                entity_id=run_id,
                idempotency_key=(
                    "universe-discovery:"
                    f"{summary.discovery_version}:{summary.signal_session}:"
                    f"{summary.source_content_hash}"
                ),
                data={
                    "source_count": summary.source_count,
                    "eligible_before_limit": summary.eligible_before_limit,
                    "nomination_count": len(summary.nominations),
                    "executable": False,
                },
                occurred_at=now,
            )
        return True

    def persist_universe_unavailability(
        self, *, disposition: UniverseNominationProfileUnavailable, recorded_at: datetime,
    ) -> bool:
        """Commit an attributable unavailable result, never a fabricated assessment."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        evidence = disposition.evidence
        identity = _id(
            f"universe-unavailable:{disposition.assessment_version}:{disposition.nomination_id}"
        )
        expected = {
            "nomination_id": disposition.nomination_id,
            "assessment_version": disposition.assessment_version,
            "disposition_policy_version": disposition.disposition_policy_version,
            "symbol": disposition.symbol, "signal_session": disposition.signal_session,
            "provider": evidence.provider, "endpoint": evidence.endpoint,
            "http_status": evidence.http_status, "status": disposition.status,
            "processing_complete": True, "evidence_complete": False,
            "eligible": False, "executable": False, "observed_at": evidence.observed_at,
        }
        with self._factory.begin() as session:
            nomination = session.execute(text("""
                SELECT n.symbol, d.signal_session FROM universe_nominations n
                JOIN universe_discovery_runs d ON d.id = n.discovery_run_id
                WHERE n.id = :id FOR UPDATE OF n
            """), {"id": disposition.nomination_id}).one_or_none()
            if nomination is None or tuple(nomination) != (
                disposition.symbol, disposition.signal_session,
            ):
                raise ValueError("Unavailable nomination identity conflicted.")
            if session.execute(text("""
                SELECT 1 FROM universe_nomination_assessments
                WHERE nomination_id = :id AND assessment_version = :version
            """), {"id": disposition.nomination_id,
                    "version": disposition.assessment_version}).scalar_one_or_none():
                raise ValueError("An assessed nomination cannot be overwritten as unavailable.")
            existing = session.execute(text("""
                SELECT * FROM universe_nomination_unavailability
                WHERE nomination_id = :id AND assessment_version = :version
            """), {"id": disposition.nomination_id,
                    "version": disposition.assessment_version}).mappings().one_or_none()
            if existing is not None:
                return existing["id"] == identity and all(
                    existing[key] == value for key, value in expected.items()
                )
            session.execute(text("""
                INSERT INTO universe_nomination_unavailability
                  (id, nomination_id, assessment_version, disposition_policy_version,
                   symbol, signal_session, provider, endpoint, http_status, status,
                   processing_complete, evidence_complete, eligible, executable,
                   observed_at, created_at)
                VALUES (:id, :nomination_id, :assessment_version, :disposition_policy_version,
                        :symbol, :signal_session, :provider, :endpoint, :http_status, :status,
                        true, false, false, false, :observed_at, :created_at)
            """), {"id": identity, **expected, "created_at": recorded_at.astimezone(UTC)})
            _append_audit(
                session, action="UNIVERSE_PROFILE_UNAVAILABLE",
                entity_type="universe_nomination_unavailability", entity_id=identity,
                idempotency_key=f"universe-unavailable:{identity}",
                data={**expected, "nomination_id": str(disposition.nomination_id)},
                occurred_at=recorded_at.astimezone(UTC),
            )
        return True

    def pending_universe_enrichments(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
        limit: int,
    ) -> tuple[UniverseEnrichmentWorkItem, ...]:
        """Return a bounded, deterministic batch of unassessed nominations."""
        if not discovery_version.strip() or not assessment_version.strip():
            raise ValueError("Discovery and assessment versions are required.")
        if not 1 <= limit <= 100:
            raise ValueError("Universe enrichment batch limit must be 1-100.")
        with self._factory() as session:
            rows = session.execute(
                text(
                    """
                    SELECT nomination.id, nomination.symbol, run.signal_session
                    FROM universe_nominations AS nomination
                    JOIN universe_discovery_runs AS run
                      ON run.id = nomination.discovery_run_id
                    LEFT JOIN universe_nomination_assessments AS assessment
                      ON assessment.nomination_id = nomination.id
                     AND assessment.assessment_version = :assessment_version
                    LEFT JOIN universe_nomination_unavailability AS unavailable
                      ON unavailable.nomination_id = nomination.id
                     AND unavailable.assessment_version = :assessment_version
                    WHERE run.signal_session = :signal_session
                      AND run.discovery_version = :discovery_version
                      AND run.complete = true
                      AND assessment.id IS NULL
                      AND unavailable.id IS NULL
                    ORDER BY nomination.liquidity_rank, nomination.symbol
                    LIMIT :limit
                    """
                ),
                {
                    "signal_session": signal_session,
                    "discovery_version": discovery_version,
                    "assessment_version": assessment_version,
                    "limit": limit,
                },
            ).mappings()
            return tuple(
                UniverseEnrichmentWorkItem(
                    nomination_id=row["id"],
                    symbol=row["symbol"],
                    signal_session=row["signal_session"],
                )
                for row in rows
            )

    def count_pending_universe_enrichments(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
    ) -> int:
        """Count nominations without a complete assessment for this version."""
        with self._factory() as session:
            return int(
                session.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM universe_nominations AS nomination
                        JOIN universe_discovery_runs AS run
                          ON run.id = nomination.discovery_run_id
                        LEFT JOIN universe_nomination_assessments AS assessment
                          ON assessment.nomination_id = nomination.id
                         AND assessment.assessment_version = :assessment_version
                        LEFT JOIN universe_nomination_unavailability AS unavailable
                          ON unavailable.nomination_id = nomination.id
                         AND unavailable.assessment_version = :assessment_version
                        WHERE run.signal_session = :signal_session
                          AND run.discovery_version = :discovery_version
                          AND run.complete = true
                          AND assessment.id IS NULL
                          AND unavailable.id IS NULL
                        """
                    ),
                    {
                        "signal_session": signal_session,
                        "discovery_version": discovery_version,
                        "assessment_version": assessment_version,
                    },
                ).scalar_one()
            )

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
        binding_marker: evaluation_cut.CutMarker | None = None,
    ) -> PaperResearchUniverse:
        """Bind eligible daily discoveries to immutable Paper-only authority.

        The session's universe policy (``paper_universe_policy``) fixes the
        target size and the nomination list read: nominations ranked within its
        nomination limit (legacy: 100, which is every nomination of a legacy
        discovery run, so legacy releases are unchanged).

        W-47 Part B (19.9.2): with ``binding_marker`` (a PUBLICATION cut marker, from the
        Part B switch on) the release and its binding are written in one transaction under
        the session's serialized publication ownership. The marker must be this
        repository's own (all five identity fields and the session). A stored row is
        returned only when that marker's own binding resolves to it (20.8.2 item 3);
        an unbound or another identity's row raises ``ReleaseBindingRefused``.
        """
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        policy = paper_universe_policy(signal_session)
        if binding_marker is not None or evaluation_only_effective(signal_session):
            binding_marker = evaluation_cut.require_publication_marker(
                binding_marker, signal_session=signal_session,
                identity=SourceIdentity.for_release(self._release, signal_session),
            )
        with self._factory.begin() as session:
            if binding_marker is not None:
                evaluation_cut.publication_lock(session, signal_session)
                evaluation_cut.verify_own_publication(session, binding_marker)
            universe = _build_research_universe(
                session, policy=policy, signal_session=signal_session,
                discovery_version=discovery_version, assessment_version=assessment_version,
                base_universe_version=base_universe_version, core_symbols=core_symbols,
                core_buckets=core_buckets,
            )
            snapshot = dict(universe.selection_snapshot)
            release_id = _id(
                f"paper-universe:{universe.policy_version}:{signal_session.isoformat()}"
            )
            now = recorded_at.astimezone(UTC)
            previous: Sequence[str] = session.execute(text("""
                SELECT decision_hash FROM paper_universe_releases
                WHERE signal_session = :signal_session AND policy_version <> :policy_version
            """), {"signal_session": signal_session,
                    "policy_version": universe.policy_version}).scalars().all()
            if previous:
                raise ValueError(
                    "Published universe cannot be replaced by another coverage policy."
                )
            if binding_marker is not None:
                evaluation_cut.record_new_release_write(
                    session, marker=binding_marker,
                    release_table=RELEASE_TABLE_PUBLICATION, release_id=release_id,
                    deployed_revision=deployed_revision(), at=now,
                )
            inserted = session.execute(
                text(
                    """
                    INSERT INTO paper_universe_releases
                      (id, policy_version, signal_session, base_universe_version,
                       target_size, core_count, dynamic_count, decision_hash,
                       selection_snapshot, paper_authority, live_authority,
                       complete, operational_usable, created_at)
                    VALUES
                      (:id, :policy_version, :signal_session, :base_universe_version,
                       :target_size, :core_count, :dynamic_count, :decision_hash,
                       CAST(:selection_snapshot AS jsonb), true, false, :complete,
                       true, :created_at)
                    ON CONFLICT (policy_version, signal_session) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": release_id,
                    "policy_version": universe.policy_version,
                    "signal_session": signal_session,
                    "base_universe_version": base_universe_version,
                    "target_size": universe.target_size,
                    "core_count": universe.core_count,
                    "dynamic_count": universe.dynamic_count,
                    "decision_hash": universe.decision_hash,
                    "selection_snapshot": _json(snapshot),
                    "complete": universe.nomination_coverage_complete,
                    "created_at": now,
                },
            ).scalar_one_or_none()
            stored = (
                session.execute(
                    text(
                        """
                        SELECT id, base_universe_version, target_size, core_count,
                               dynamic_count, decision_hash, selection_snapshot,
                               paper_authority, live_authority, complete, operational_usable
                        FROM paper_universe_releases
                        WHERE policy_version = :policy_version
                          AND signal_session = :signal_session
                        """
                    ),
                    {
                        "policy_version": universe.policy_version,
                        "signal_session": signal_session,
                    },
                )
                .mappings()
                .one()
            )
            if (
                stored["id"] != release_id
                or stored["base_universe_version"] != base_universe_version
                or stored["target_size"] != universe.target_size
                or stored["core_count"] != universe.core_count
                or stored["dynamic_count"] != universe.dynamic_count
                or stored["decision_hash"] != universe.decision_hash
                or stored["selection_snapshot"] != snapshot
                or stored["paper_authority"] is not True
                or stored["live_authority"] is not False
                or stored["complete"] is not universe.nomination_coverage_complete
                or stored["operational_usable"] is not True
            ):
                raise ValueError("Paper research universe authority conflicted.")
            if inserted is not None:
                _append_audit(
                    session,
                    action="PAPER_RESEARCH_UNIVERSE_RELEASED",
                    entity_type="paper_universe_release",
                    entity_id=release_id,
                    idempotency_key=f"paper-universe-release:{universe.decision_hash}",
                    data={
                        "policy_version": universe.policy_version,
                        "signal_session": signal_session,
                        "core_count": universe.core_count,
                        "dynamic_count": universe.dynamic_count,
                        "paper_authority": True,
                        "live_authority": False,
                    },
                    occurred_at=now,
                )
            if binding_marker is not None and inserted is not None:
                if not evaluation_cut.bind_release(
                    session, marker=binding_marker,
                    release_table=RELEASE_TABLE_PUBLICATION, release_id=release_id,
                    policy_version=universe.policy_version,
                    decision_hash=universe.decision_hash, bound_at=now,
                ):
                    raise evaluation_cut.ReleaseBindingRefused(
                        "The new release could not be bound to this cut.")
            elif binding_marker is not None:
                # Stored by a writer without the lock after the check above: still refused
                # unless it is this marker's own (19.9.2).
                evaluation_cut.verify_own_publication(session, binding_marker)
            return universe

    def resolve_evidence_research_universe(
        self,
        *,
        signal_session: date,
        discovery_version: str,
        assessment_version: str,
        base_universe_version: str,
        core_symbols: tuple[str, ...],
        core_buckets: tuple[tuple[str, str], ...],
        recorded_at: datetime,
        marker: evaluation_cut.CutMarker,
    ) -> PaperResearchUniverse:
        """W-47 Part B (B-3, Q8; 19.9): the session's evidence-only universe release.

        The same deterministic universe as a publication cut, with its own snapshot
        (``build_evidence_snapshot``: entry authority DISABLED, the FROZEN activation row
        and the source identity, no ``paper_authority`` key) and decision hash, written to
        ``paper_research_universe_evidence`` and bound to the EVALUATION_ONLY marker in
        one transaction under the session's publication ownership. Never touches
        ``paper_universe_releases``.
        """
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        if marker.signal_session != signal_session:
            raise ValueError("The evidence release binds only its own cut marker.")
        policy = paper_universe_policy(signal_session)
        if marker.identity.source_universe_policy_version != policy.complete_version:
            raise ValueError("The cut marker's policy family is not the session's.")
        with self._factory.begin() as session:
            evaluation_cut.publication_lock(session, signal_session)
            universe = _build_research_universe(
                session, policy=policy, signal_session=signal_session,
                discovery_version=discovery_version, assessment_version=assessment_version,
                base_universe_version=base_universe_version, core_symbols=core_symbols,
                core_buckets=core_buckets,
            )
            assert marker.activation_event_id is not None
            snapshot = build_evidence_snapshot(
                universe.selection_snapshot,
                activation_event_id=str(marker.activation_event_id),
                source_identity=marker.identity.as_json(),
            )
            decision_hash = hashlib.sha256(
                json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            evaluation_cut.record_new_release_write(
                session, marker=marker, release_table=RELEASE_TABLE_EVIDENCE,
                release_id=evaluation_cut.evidence_release_id(
                    marker.identity, universe.policy_version, signal_session),
                deployed_revision=deployed_revision(), at=recorded_at,
            )
            evaluation_cut.write_evidence_release(
                session, marker=marker, policy_version=universe.policy_version,
                base_universe_version=base_universe_version,
                target_size=universe.target_size, core_count=universe.core_count,
                dynamic_count=universe.dynamic_count, decision_hash=decision_hash,
                selection_snapshot=snapshot,
                complete=universe.nomination_coverage_complete,
                recorded_at=recorded_at.astimezone(UTC),
            )
            return replace(universe, decision_hash=decision_hash, selection_snapshot=snapshot)

    def reserve_evaluation_cut(
        self, *, signal_session: date, mode: str, activation_event_id: uuid.UUID | None,
        reserved_at: datetime,
    ) -> evaluation_cut.CutMarker:
        """Reserve this release's cut marker for the session (B-2 Q11; 19.9.2)."""
        with self._factory.begin() as session:
            return evaluation_cut.reserve_marker(
                session, identity=SourceIdentity.for_release(self._release, signal_session),
                signal_session=signal_session, mode=mode, deployed_revision=deployed_revision(),
                activation_event_id=activation_event_id, reserved_at=reserved_at,
            )

    def record_evaluation_cut_work(self, *, signal_session: date, at: datetime) -> bool:
        """This cycle does cut work on the session's not yet complete cut (14.1 item 6):
        under a revision other than the marker's, the cut's provenance must be shown."""
        with self._factory.begin() as session:
            marker = evaluation_cut.read_marker(
                session, SourceIdentity.for_release(self._release, signal_session),
                signal_session,
            )
            if marker is None:
                return False
            return evaluation_cut.record_cut_work_revision(
                session, marker=marker, deployed_revision=deployed_revision(), at=at,
            )

    def get_evaluation_only_state(
        self, *, identity: SourceIdentity,
    ) -> evaluation_cut.EvaluationOnlyState | None:
        with self._factory() as session:
            return evaluation_cut.read_evaluation_only_state(session, identity)

    def persist_evaluation_only_state(
        self, *, identity: SourceIdentity, state: evaluation_cut.EvaluationOnlyState,
    ) -> None:
        with self._factory.begin() as session:
            evaluation_cut.write_evaluation_only_state(session, identity, state)

    def persist_universe_assessment(
        self,
        *,
        assessment: UniverseNominationAssessment,
        profile_response: MassiveTickerReferenceResponse,
        bars_response: MassiveDailyBarsResponse,
        history_sessions: tuple[MarketSession, ...],
        recorded_at: datetime,
    ) -> bool:
        """Persist immutable evidence without granting universe or order authority."""
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware.")
        if assessment.executable:
            raise ValueError("Universe assessment cannot carry execution authority.")
        if (
            profile_response.symbol != assessment.symbol
            or bars_response.symbol != assessment.symbol
            or not history_sessions
            or history_sessions[-1].session_date != assessment.signal_session
            or profile_response.result != profile_response.raw_payload.get("results")
        ):
            raise ValueError("Universe assessment source identity is inconsistent.")

        now = recorded_at.astimezone(UTC)
        profile_envelope = {
            "request": {
                "symbol": assessment.symbol,
                "date": assessment.signal_session,
            },
            "response": profile_response.raw_payload,
        }
        bars_envelope = {
            "request": {
                "symbol": assessment.symbol,
                "start": history_sessions[0].session_date,
                "end": history_sessions[-1].session_date,
                "adjusted": True,
            },
            "response": bars_response.raw_payload,
        }
        profile_hash = _hash_json(profile_envelope)
        bars_hash = _hash_json(bars_envelope)
        profile_payload_id = _id(f"raw:massive:{profile_hash}")
        bars_payload_id = _id(f"raw:massive:{bars_hash}")
        assessment_id = _id(
            f"universe-assessment:{assessment.assessment_version}:{assessment.nomination_id}"
        )
        with self._factory.begin() as session:
            nomination = (
                session.execute(
                    text(
                        """
                    SELECT nomination.symbol, run.signal_session
                    FROM universe_nominations AS nomination
                    JOIN universe_discovery_runs AS run
                      ON run.id = nomination.discovery_run_id
                    WHERE nomination.id = :nomination_id
                    FOR UPDATE OF nomination
                    """
                    ),
                    {"nomination_id": assessment.nomination_id},
                )
                .mappings()
                .one_or_none()
            )
            if nomination is None or (nomination["symbol"], nomination["signal_session"]) != (
                assessment.symbol,
                assessment.signal_session,
            ):
                raise ValueError("Universe assessment nomination identity is inconsistent.")

            if session.execute(text("""
                SELECT 1 FROM universe_nomination_unavailability
                WHERE nomination_id = :id AND assessment_version = :version
            """), {"id": assessment.nomination_id,
                    "version": assessment.assessment_version}).scalar_one_or_none():
                raise ValueError(
                    "Unavailable nomination evidence cannot be replaced by assessment."
                )

            for payload_id, endpoint, content_hash, envelope in (
                (
                    profile_payload_id,
                    "/v3/reference/tickers/{symbol}",
                    profile_hash,
                    profile_envelope,
                ),
                (
                    bars_payload_id,
                    "/v2/aggs/ticker/{symbol}/range/1/day/{start}/{end}",
                    bars_hash,
                    bars_envelope,
                ),
            ):
                session.execute(
                    text(
                        """
                        INSERT INTO raw_provider_payloads
                          (id, provider, endpoint, content_hash, retrieved_at, payload)
                        VALUES (:id, 'massive', :endpoint, :content_hash,
                                :retrieved_at, CAST(:payload AS jsonb))
                        ON CONFLICT (provider, content_hash) DO NOTHING
                        """
                    ),
                    {
                        "id": payload_id,
                        "endpoint": endpoint,
                        "content_hash": content_hash,
                        "retrieved_at": now,
                        "payload": _json(envelope),
                    },
                )

            existing = (
                session.execute(
                    text(
                        """
                    SELECT profile_payload_id, bars_payload_id, ticker_type,
                           listing_sessions, latest_close, median_dollar_volume_20,
                           eligible, status, reason_codes, executable
                    FROM universe_nomination_assessments
                    WHERE id = :id
                    """
                    ),
                    {"id": assessment_id},
                )
                .mappings()
                .one_or_none()
            )
            expected = {
                "profile_payload_id": profile_payload_id,
                "bars_payload_id": bars_payload_id,
                "ticker_type": assessment.ticker_type,
                "listing_sessions": assessment.listing_sessions,
                "latest_close": assessment.latest_close,
                "median_dollar_volume_20": assessment.median_dollar_volume_20,
                "eligible": assessment.eligible,
                "status": assessment.status,
                "reason_codes": list(assessment.reason_codes),
                "executable": False,
            }
            if existing is not None:
                return all(existing[key] == value for key, value in expected.items())

            session.execute(
                text(
                    """
                    INSERT INTO universe_nomination_assessments
                      (id, nomination_id, assessment_version, profile_payload_id,
                       bars_payload_id, ticker_type, listing_sessions, latest_close,
                       median_dollar_volume_20, eligible, status, reason_codes,
                       complete, executable, created_at)
                    VALUES
                      (:id, :nomination_id, :assessment_version, :profile_payload_id,
                       :bars_payload_id, :ticker_type, :listing_sessions, :latest_close,
                       :median_dollar_volume_20, :eligible, :status,
                       CAST(:reason_codes AS jsonb), true, false, :created_at)
                    """
                ),
                {
                    "id": assessment_id,
                    "nomination_id": assessment.nomination_id,
                    "assessment_version": assessment.assessment_version,
                    "profile_payload_id": profile_payload_id,
                    "bars_payload_id": bars_payload_id,
                    "ticker_type": assessment.ticker_type,
                    "listing_sessions": assessment.listing_sessions,
                    "latest_close": assessment.latest_close,
                    "median_dollar_volume_20": assessment.median_dollar_volume_20,
                    "eligible": assessment.eligible,
                    "status": assessment.status,
                    "reason_codes": _json(assessment.reason_codes),
                    "created_at": now,
                },
            )
            _append_audit(
                session,
                action="UNIVERSE_NOMINATION_ASSESSED",
                entity_type="universe_nomination_assessment",
                entity_id=assessment_id,
                idempotency_key=(
                    "universe-assessment:"
                    f"{assessment.assessment_version}:{assessment.nomination_id}"
                ),
                data={
                    "symbol": assessment.symbol,
                    "status": assessment.status,
                    "reason_codes": list(assessment.reason_codes),
                    "executable": False,
                },
                occurred_at=now,
            )
        return True

    def persist_sensor_data(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        recorded_at: datetime,
    ) -> bool:
        """Persist regime-sensor lineage. Return false on conflicting bar facts."""
        if recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware.")
        if not bars:
            raise ValueError("At least one normalized sensor bar is required.")
        symbol = symbol.upper()
        instrument_id = _id(f"instrument:{symbol}")
        payload_envelope = {
            "request": {
                "symbol": symbol,
                "start": bars[0].bar.session.isoformat(),
                "end": bars[-1].bar.session.isoformat(),
                "adjusted": True,
            },
            "response": provider_response.raw_payload,
        }
        payload_hash = _hash_json(payload_envelope)
        payload_id = _id(f"raw:massive:{payload_hash}")
        now = recorded_at.astimezone(UTC)
        with self._factory.begin() as session:
            # Publish and latest-authority validation share the activation boundary.
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation', 0))"
            ))
            _store_sessions(session, sessions, now)
            session.execute(
                text(
                    """
                    INSERT INTO instruments
                      (id, symbol, asset_type, exchange, currency, is_active, created_at)
                    VALUES (:id, :symbol, 'MARKET_SENSOR', 'US', 'USD', true, :created_at)
                    ON CONFLICT (symbol) DO NOTHING
                    """
                ),
                {"id": instrument_id, "symbol": symbol, "created_at": now},
            )
            session.execute(
                text(
                    """
                    INSERT INTO raw_provider_payloads
                      (id, provider, endpoint, content_hash, retrieved_at, payload)
                    VALUES (:id, 'massive', '/v2/aggs/ticker', :content_hash,
                            :retrieved_at, CAST(:payload AS jsonb))
                    ON CONFLICT (provider, content_hash) DO NOTHING
                    """
                ),
                {
                    "id": payload_id,
                    "content_hash": payload_hash,
                    "retrieved_at": now,
                    "payload": _json(payload_envelope),
                },
            )
            store_result = _store_bars(session, instrument_id, payload_id, bars)
            _audit_bar_revisions(
                session,
                symbol=symbol,
                instrument_id=instrument_id,
                sessions=store_result.revised_sessions,
                occurred_at=now,
            )
            conflict = store_result.conflict_session
            if conflict is None:
                return True
            _append_audit(
                session,
                action="SENSOR_BAR_CONFLICT_QUARANTINED",
                entity_type="instrument",
                entity_id=instrument_id,
                idempotency_key=f"sensor-bar-conflict:{symbol}:{conflict}",
                data={"symbol": symbol, "session": conflict},
                occurred_at=now,
            )
            return False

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
        return self._persist_evaluation(
            symbol=symbol, sessions=sessions, bars=bars, provider_response=provider_response,
            evaluation=evaluation, regime=regime, evaluation_status=evaluation_status,
            plan=plan, recorded_at=recorded_at, frozen_activation_event_id=None,
        )

    def persist_evaluation_only(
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
        activation_event_id: uuid.UUID,
    ) -> PersistedOutcome:
        """W-47 Part B (B-2 step 4): the dedicated evaluation-only persistence branch.

        A separate method, not a flag on ``persist_outcome``. Under the same activation
        lock it requires the latest activation row to be FROZEN with no Paper or Live
        authority, to be exactly ``activation_event_id``, and to bind a version, parameter
        hash and code hash equal to the stored ``strategy_versions`` and
        ``strategy_parameter_sets`` rows and to this repository's release. It never runs the
        BASELINE bootstrap (no ``strategy_versions`` or activation insert), refuses any plan
        and writes only ``ENTRY_AUTHORITY_DISABLED`` or ``REJECTED`` evaluations. Ordinary
        publication verification (``_verify_promoted_release``) is unchanged.
        """
        if plan is not None:
            raise ValueError("An evaluation-only cut never publishes a plan.")
        if evaluation_status not in EVALUATION_ONLY_STATUSES or (
            (evaluation.candidate is None) != (evaluation_status == "REJECTED")
        ):
            raise ValueError("Evaluation-only status does not match the evaluation.")
        if not isinstance(activation_event_id, uuid.UUID):
            raise ValueError("The FROZEN activation row identity is required.")
        return self._persist_evaluation(
            symbol=symbol, sessions=sessions, bars=bars, provider_response=provider_response,
            evaluation=evaluation, regime=regime, evaluation_status=evaluation_status,
            plan=None, recorded_at=recorded_at,
            frozen_activation_event_id=activation_event_id,
        )

    def _persist_evaluation(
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
        frozen_activation_event_id: uuid.UUID | None,
    ) -> PersistedOutcome:
        evaluation_only = frozen_activation_event_id is not None
        if evaluation_only and plan is not None:
            raise ValueError("An evaluation-only cut never publishes a plan.")
        if recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware.")
        if not bars:
            raise ValueError("At least one normalized bar is required.")
        symbol = symbol.upper()
        instrument_id = _id(f"instrument:{symbol}")
        release = self._release
        strategy_version_id = _id(f"strategy:{release.strategy_id}:{release.version}")
        evaluation_key = (
            f"{release.strategy_id}:{release.version}:{symbol}:{bars[-1].bar.session}"
        )
        evaluation_id = _id(f"evaluation:{evaluation_key}")
        input_hash = _input_hash(bars, regime, release)
        snapshot = _evaluation_snapshot(
            evaluation, bars, regime, evaluation_status, release
        )
        decision_hash = _hash_json(snapshot)
        setup_key = None
        if evaluation.candidate is not None:
            setup_key = ":".join(
                (
                    release.strategy_id,
                    release.version,
                    symbol,
                    evaluation.candidate.pivot_session.isoformat(),
                    evaluation.candidate.signal_session.isoformat(),
                )
            )
        signal_id = _id(f"signal:{setup_key}") if setup_key is not None else None
        trade_plan_id = _id(f"plan:{plan.decision_hash}") if plan is not None else None
        if plan is not None and plan.setup_key != setup_key:
            raise ValueError("Trade Plan setup identity does not match its evaluation.")
        universe_snapshot = evaluation.decision_snapshot.get("universe")
        universe_bucket = (
            universe_snapshot.get("bucket")
            if isinstance(universe_snapshot, dict)
            else None
        )
        dynamic_member = universe_bucket == "dynamic_candidate"
        membership_name = "PAPER_DYNAMIC" if dynamic_member else "CORE"
        membership_reason = (
            "Deterministic daily Paper research universe release"
            if dynamic_member
            else "Reviewed Core Universe anchor"
        )
        payload_envelope = {
            "request": {
                "symbol": symbol,
                "start": bars[0].bar.session.isoformat(),
                "end": bars[-1].bar.session.isoformat(),
                "adjusted": True,
            },
            "response": provider_response.raw_payload,
        }
        payload_hash = _hash_json(payload_envelope)
        payload_id = _id(f"raw:massive:{payload_hash}")
        now = recorded_at.astimezone(UTC)

        with self._factory.begin() as session:
            # Publish and latest-authority validation share the activation boundary.
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation', 0))"
            ))
            _store_sessions(session, sessions, now)
            session.execute(
                text(
                    """
                    INSERT INTO instruments
                      (id, symbol, asset_type, exchange, currency, is_active, created_at)
                    VALUES (:id, :symbol, 'EQUITY_OR_ETF', 'US', 'USD', true, :created_at)
                    ON CONFLICT (symbol) DO NOTHING
                    """
                ),
                {"id": instrument_id, "symbol": symbol, "created_at": now},
            )
            session.execute(
                text(
                    """
                    INSERT INTO universe_memberships
                      (id, instrument_id, universe, effective_from, effective_through,
                       review_status, reason, created_at)
                    VALUES (:id, :instrument_id, :universe, :effective_from, NULL,
                            'ACTIVE', :reason, :created_at)
                    ON CONFLICT (instrument_id, universe, effective_from) DO NOTHING
                    """
                ),
                {
                    "id": _id(
                        f"membership:{membership_name}:{symbol}:"
                        f"{bars[-1].bar.session}"
                    ),
                    "instrument_id": instrument_id,
                    "universe": membership_name,
                    "effective_from": bars[-1].bar.session,
                    "reason": membership_reason,
                    "created_at": now,
                },
            )
            session.execute(
                text(
                    """
                    INSERT INTO raw_provider_payloads
                      (id, provider, endpoint, content_hash, retrieved_at, payload)
                    VALUES (:id, 'massive', '/v2/aggs/ticker', :content_hash,
                            :retrieved_at, CAST(:payload AS jsonb))
                    ON CONFLICT (provider, content_hash) DO NOTHING
                    """
                ),
                {
                    "id": payload_id,
                    "content_hash": payload_hash,
                    "retrieved_at": now,
                    "payload": _json(payload_envelope),
                },
            )

            store_result = _store_bars(session, instrument_id, payload_id, bars)
            _audit_bar_revisions(
                session,
                symbol=symbol,
                instrument_id=instrument_id,
                sessions=store_result.revised_sessions,
                occurred_at=now,
            )
            conflict = store_result.conflict_session
            if conflict is not None:
                _append_audit(
                    session,
                    action="DAILY_BAR_CONFLICT_QUARANTINED",
                    entity_type="instrument",
                    entity_id=instrument_id,
                    idempotency_key=f"bar-conflict:{symbol}:{conflict}",
                    data={"symbol": symbol, "session": conflict},
                    occurred_at=now,
                )
                return PersistedOutcome(evaluation_id, None, None, False, False, quarantined=True)

            if evaluation_only:
                assert frozen_activation_event_id is not None
                strategy_version_id = _verify_frozen_release(
                    session, release, activation_event_id=frozen_activation_event_id,
                )
            else:
                strategy_version_id = self._bootstrap_or_verify_release(
                    session, release, strategy_version_id, now,
                )
            feature_id = _id(f"features:{evaluation_key}:{input_hash}")
            session.execute(
                text(
                    """
                    INSERT INTO feature_snapshots
                      (id, instrument_id, strategy_version_id, signal_session,
                       input_hash, features, created_at)
                    VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                            :input_hash, CAST(:features AS jsonb), :created_at)
                    ON CONFLICT (instrument_id, strategy_version_id, signal_session) DO NOTHING
                    """
                ),
                {
                    "id": feature_id,
                    "instrument_id": instrument_id,
                    "strategy_version_id": strategy_version_id,
                    "signal_session": bars[-1].bar.session,
                    "input_hash": input_hash,
                    # Portfolio selection is a decision-envelope fact, not a
                    # market feature.  Persist only the immutable strategy
                    # feature payload here so the execution verifier can bind
                    # the feature row to ``decision_snapshot["features"]``.
                    "features": _json(snapshot["features"]),
                    "created_at": now,
                },
            )

            existing_hash = session.execute(
                text(
                    """
                    SELECT decision_hash FROM strategy_evaluations
                    WHERE instrument_id = :instrument_id
                      AND strategy_version_id = :strategy_version_id
                      AND signal_session = :signal_session
                    """
                ),
                {
                    "instrument_id": instrument_id,
                    "strategy_version_id": strategy_version_id,
                    "signal_session": bars[-1].bar.session,
                },
            ).scalar_one_or_none()
            if existing_hash is not None and existing_hash != decision_hash:
                _append_audit(
                    session,
                    action="EVALUATION_INPUT_CONFLICT_QUARANTINED",
                    entity_type="instrument",
                    entity_id=instrument_id,
                    idempotency_key=f"evaluation-conflict:{evaluation_key}:{decision_hash}",
                    data={"evaluation_key": evaluation_key, "new_decision_hash": decision_hash},
                    occurred_at=now,
                )
                return PersistedOutcome(evaluation_id, None, None, False, False, quarantined=True)

            inserted_evaluation = session.execute(
                text(
                    """
                    INSERT INTO strategy_evaluations
                      (id, instrument_id, strategy_version_id, signal_session, input_hash,
                       decision_hash, status, selected_pivot_session, rejection_reasons,
                       decision_snapshot, created_at)
                    VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                            :input_hash, :decision_hash, :status, :pivot_session,
                            CAST(:reasons AS jsonb), CAST(:snapshot AS jsonb), :created_at)
                    ON CONFLICT (instrument_id, strategy_version_id, signal_session) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": evaluation_id,
                    "instrument_id": instrument_id,
                    "strategy_version_id": strategy_version_id,
                    "signal_session": bars[-1].bar.session,
                    "input_hash": input_hash,
                    "decision_hash": decision_hash,
                    "status": evaluation_status,
                    "pivot_session": (
                        evaluation.candidate.pivot_session if evaluation.candidate else None
                    ),
                    "reasons": _json(list(evaluation.rejection_reasons)),
                    "snapshot": _json(snapshot),
                    "created_at": now,
                },
            ).scalar_one_or_none()
            created_evaluation = inserted_evaluation is not None
            if not created_evaluation and existing_hash is None:
                concurrent_hash: str = session.execute(
                    text(
                        """
                        SELECT decision_hash FROM strategy_evaluations
                        WHERE instrument_id = :instrument_id
                          AND strategy_version_id = :strategy_version_id
                          AND signal_session = :signal_session
                        """
                    ),
                    {
                        "instrument_id": instrument_id,
                        "strategy_version_id": strategy_version_id,
                        "signal_session": bars[-1].bar.session,
                    },
                ).scalar_one()
                if concurrent_hash != decision_hash:
                    _append_audit(
                        session,
                        action="EVALUATION_INPUT_CONFLICT_QUARANTINED",
                        entity_type="instrument",
                        entity_id=instrument_id,
                        idempotency_key=f"evaluation-conflict:{evaluation_key}:{decision_hash}",
                        data={
                            "evaluation_key": evaluation_key,
                            "new_decision_hash": decision_hash,
                        },
                        occurred_at=now,
                    )
                    return PersistedOutcome(
                        evaluation_id, None, None, False, False, quarantined=True
                    )
            _append_audit(
                session,
                action="CHAMPION_EVALUATED",
                entity_type="strategy_evaluation",
                entity_id=evaluation_id,
                idempotency_key=f"evaluation:{decision_hash}",
                data={
                    "symbol": symbol,
                    "status": evaluation_status,
                    "decision_hash": decision_hash,
                },
                occurred_at=now,
            )

            if signal_id is not None and setup_key is not None:
                assert evaluation.candidate is not None
                session.execute(
                    text(
                        """
                        INSERT INTO signals
                          (id, instrument_id, strategy_version_id, signal_session, pivot_session,
                           decision_snapshot, created_at, setup_key, decision_hash)
                        VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                                :pivot_session, CAST(:snapshot AS jsonb), :created_at,
                                :setup_key, :decision_hash)
                        ON CONFLICT (setup_key) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "id": signal_id,
                        "instrument_id": instrument_id,
                        "strategy_version_id": strategy_version_id,
                        "signal_session": evaluation.candidate.signal_session,
                        "pivot_session": evaluation.candidate.pivot_session,
                        "snapshot": _json(snapshot),
                        "created_at": now,
                        "setup_key": setup_key,
                        "decision_hash": decision_hash,
                    },
                )
                _append_audit(
                    session,
                    action="CHAMPION_SIGNAL_STORED",
                    entity_type="signal",
                    entity_id=signal_id,
                    idempotency_key=f"signal:{decision_hash}",
                    data={
                        "symbol": symbol,
                        "evaluation_status": evaluation_status,
                        "setup_key": setup_key,
                    },
                    occurred_at=now,
                )
                if plan is None:
                    selection = evaluation.decision_snapshot.get("portfolio_selection")
                    selection_codes = (
                        selection.get("reason_codes") if isinstance(selection, dict) else None
                    )
                    _append_audit(
                        session,
                        action="PAPER_TRADE_PLAN_NOT_PUBLISHED",
                        entity_type="signal",
                        entity_id=signal_id,
                        idempotency_key=f"plan-skipped:{decision_hash}",
                        data={
                            "symbol": symbol,
                            "reason": (
                                ENTRY_AUTHORITY_DISABLED if evaluation_only
                                else "CAPACITY_OR_MINIMUM_SIZE"
                            ),
                            # Exact portfolio-selection codes (e.g. the holdings
                            # policy), as in the evaluation snapshot.
                            "selection_reason_codes": (
                                list(selection_codes)
                                if isinstance(selection_codes, list)
                                else []
                            ),
                            "submission_enabled": False,
                        },
                        occurred_at=now,
                    )

            created_plan = False
            if plan is not None and signal_id is not None and trade_plan_id is not None:
                created_plan = (
                    session.execute(
                        text(
                            """
                            INSERT INTO trade_plans
                              (id, signal_id, portfolio, revision, state, entry_trigger,
                               maximum_entry, initial_stop, quantity, valid_from, expires_at,
                               published_at, decision_hash, planned_risk, maximum_notional,
                               exit_lifecycle, decision_snapshot, research_packet_id)
                            VALUES (:id, :signal_id, :portfolio, 1, :state, :entry_trigger,
                                    :maximum_entry, :initial_stop, :quantity, :valid_from,
                                    :expires_at, :published_at, :decision_hash, :planned_risk,
                                    :maximum_notional, CAST(:exit_lifecycle AS jsonb),
                                    CAST(:decision_snapshot AS jsonb), NULL)
                            ON CONFLICT (decision_hash) DO NOTHING
                            RETURNING id
                            """
                        ),
                        {
                            "id": trade_plan_id,
                            "signal_id": signal_id,
                            "portfolio": plan.portfolio,
                            "state": plan.state,
                            "entry_trigger": plan.entry_trigger,
                            "maximum_entry": plan.maximum_entry,
                            "initial_stop": plan.initial_stop,
                            "quantity": plan.quantity,
                            "valid_from": plan.valid_from,
                            "expires_at": plan.expires_at,
                            "published_at": now,
                            "decision_hash": plan.decision_hash,
                            "planned_risk": plan.planned_risk,
                            "maximum_notional": plan.maximum_notional,
                            "exit_lifecycle": _json(lifecycle_snapshot(plan.exit_lifecycle)),
                            "decision_snapshot": _json(plan_snapshot(plan)),
                        },
                    ).scalar_one_or_none()
                    is not None
                )
                sector_record = (
                    universe_snapshot.get("sector")
                    if isinstance(universe_snapshot, dict)
                    else None
                )
                if isinstance(sector_record, dict):
                    # Frozen at publication for the plan's whole life (N-05).
                    session.execute(
                        text(
                            """
                            INSERT INTO paper_plan_sectors
                              (trade_plan_id, symbol, signal_session, canonical_sector,
                               classification_status, source_sha256, fetch_date,
                               policy_version, recorded_at)
                            VALUES (:trade_plan_id, :symbol, :signal_session,
                                    :canonical_sector, :status, :source_sha256,
                                    :fetch_date, :policy_version, :recorded_at)
                            ON CONFLICT (trade_plan_id) DO NOTHING
                            """
                        ),
                        {
                            "trade_plan_id": trade_plan_id,
                            "symbol": symbol,
                            "signal_session": bars[-1].bar.session,
                            "canonical_sector": sector_record.get("canonical_sector"),
                            "status": sector_record.get("status"),
                            "source_sha256": sector_record.get("source_sha256"),
                            "fetch_date": (
                                None
                                if sector_record.get("fetch_date") is None
                                else date.fromisoformat(str(sector_record["fetch_date"]))
                            ),
                            "policy_version": sector_record.get("policy_version"),
                            "recorded_at": now,
                        },
                    )
                origin_record = (
                    universe_snapshot.get("origin")
                    if isinstance(universe_snapshot, dict)
                    else None
                )
                if isinstance(origin_record, dict):
                    # W-34: origin tier and universe release identity, frozen at
                    # publication from the plan's hash-bound evaluation snapshot.
                    session.execute(
                        text(
                            """
                            INSERT INTO paper_plan_universe_origins
                              (trade_plan_id, symbol, signal_session, origin_tier,
                               tier_policy_version, universe_policy_version,
                               universe_decision_hash, recorded_at)
                            VALUES (:trade_plan_id, :symbol, :signal_session, :origin_tier,
                                    :tier_policy_version, :universe_policy_version,
                                    :universe_decision_hash, :recorded_at)
                            ON CONFLICT (trade_plan_id) DO NOTHING
                            """
                        ),
                        {
                            "trade_plan_id": trade_plan_id,
                            "symbol": symbol,
                            "signal_session": bars[-1].bar.session,
                            "origin_tier": origin_record.get("tier"),
                            "tier_policy_version": origin_record.get("tier_policy_version"),
                            "universe_policy_version": origin_record.get(
                                "universe_policy_version"
                            ),
                            "universe_decision_hash": origin_record.get(
                                "universe_decision_hash"
                            ),
                            "recorded_at": now,
                        },
                    )
                _append_audit(
                    session,
                    action="PAPER_TRADE_PLAN_PUBLISHED",
                    entity_type="trade_plan",
                    entity_id=trade_plan_id,
                    idempotency_key=f"plan:{plan.decision_hash}",
                    data={
                        "portfolio": plan.portfolio,
                        "symbol": symbol,
                        "state": plan.state,
                        "submission_enabled": False,
                        "decision_hash": plan.decision_hash,
                    },
                    occurred_at=now,
                )
                asset_type: object = session.execute(
                    text("SELECT asset_type FROM instruments WHERE id = :id"),
                    {"id": instrument_id},
                ).scalar_one()
                if asset_type != EXECUTABLE_ASSET_TYPE:
                    # The instrument row was first written with another type
                    # (e.g. QQQ/XLK as MARKET_SENSOR, never overwritten), so the
                    # Paper worker can never execute this plan. Publication and
                    # its decision hash stay unchanged; the mismatch is recorded.
                    _append_audit(
                        session,
                        action="CHAMPION_PLAN_NOT_EXECUTABLE",
                        entity_type="trade_plan",
                        entity_id=trade_plan_id,
                        idempotency_key=f"plan-not-executable:{plan.decision_hash}",
                        data={
                            "symbol": symbol,
                            "decision_hash": plan.decision_hash,
                            "reason": "INSTRUMENT_ASSET_TYPE_NOT_EXECUTABLE",
                            "asset_type": str(asset_type),
                            "executable_asset_type": EXECUTABLE_ASSET_TYPE,
                        },
                        occurred_at=now,
                    )
                    return PersistedOutcome(
                        evaluation_id,
                        signal_id,
                        trade_plan_id,
                        created_evaluation,
                        created_plan,
                        plan_not_executable=True,
                    )
            return PersistedOutcome(
                evaluation_id,
                signal_id,
                trade_plan_id,
                created_evaluation,
                created_plan,
            )

    def _bootstrap_or_verify_release(
        self, session: Session, release: StrategyRelease, strategy_version_id: uuid.UUID,
        now: datetime,
    ) -> uuid.UUID:
        """The publication path's identity step, unchanged: BASELINE bootstrap or the
        promoted-release verifier; returns the evaluation's strategy version id."""
        session.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status, activated_at)
                VALUES (:id, :strategy_id, :version, :parameter_hash, :code_hash,
                        'ACTIVE', :activated_at)
                ON CONFLICT (strategy_id, version) DO NOTHING
                """
            ),
            {
                "id": strategy_version_id,
                "strategy_id": release.strategy_id,
                "version": release.version,
                "parameter_hash": release.parameter_hash,
                "code_hash": release.code_hash,
                "activated_at": now,
            },
        )
        if release == BASELINE_RELEASE:
            session.execute(
                text(
                    """
                INSERT INTO strategy_parameter_sets
                  (id, strategy_version_id, source_hypothesis_id, schema_version,
                   family, parameter_hash, parameters, created_at)
                VALUES
                  (:id, :strategy_version_id, NULL, :schema_version,
                   'trend_pullback_v1', :parameter_hash,
                   CAST(:parameters AS jsonb), :created_at)
                ON CONFLICT (strategy_version_id) DO NOTHING
                    """
                ),
                {
                    "id": _id(
                        "strategy-parameters:"
                        f"{release.strategy_id}:{release.version}"
                    ),
                    "strategy_version_id": strategy_version_id,
                    "schema_version": PARAMETER_SCHEMA_VERSION,
                    "parameter_hash": release.parameter_hash,
                    "parameters": _json(release.parameters.as_json_value()),
                    "created_at": now,
                },
            )
            session.execute(
                text(
                    """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES
                  (:id, :strategy_version_id, NULL, NULL, 'BASELINE',
                   CAST(:reason_codes AS jsonb), :idempotency_key,
                   true, false, :occurred_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": _id(
                        "strategy-activation:"
                        f"{release.strategy_id}:{release.version}"
                    ),
                    "strategy_version_id": strategy_version_id,
                    "reason_codes": _json(
                        ["RESEARCH_12_POLICY_BOUND_BASELINE_RELEASE"]
                    ),
                    "idempotency_key": (
                        "strategy-baseline:"
                        f"{release.strategy_id}:{release.version}"
                    ),
                    "occurred_at": now,
                },
            )
        else:
            # Governance owns non-baseline version identities. Its immutable
            # UUID is not the bootstrap namespace used by this repository.
            strategy_version_id = session.execute(
                text(
                    "SELECT id FROM strategy_versions "
                    "WHERE strategy_id=:strategy_id AND version=:version"
                ),
                {"strategy_id": release.strategy_id, "version": release.version},
            ).scalar_one()
            _verify_promoted_release(session, release, strategy_version_id)
        return strategy_version_id

    def persist_matured_shadow_outcomes(self, *, recorded_at: datetime) -> int:
        """Append every newly matured close-to-close candidate outcome.

        This is the pass at the end of the Champion run (before the forward refresh): it
        stamps the cycle's ``now`` and writes no maturation-pass row (18.2, 18.4). A
        missing horizon bar or a failed split lookup stays pending here (20.8.2 item 2).
        W-47 Part B: a setup-qualified evaluation of a signal session on or after the
        switch matures only with its terminal state row in the same transaction (B-4,
        18.5); every other evaluation matures exactly as before.
        """
        if recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware.")
        return self._mature(pass_clock_at=recorded_at.astimezone(UTC), refresh=None)[0]

    def _mature(
        self, *, pass_clock_at: datetime, refresh: PostRefreshEvidence | None,
    ) -> tuple[int, int]:
        """(outcomes written, states written), all stamped ``pass_clock_at`` (18.4).

        ``refresh`` is None for the pass before the forward refresh.
        """
        now = pass_clock_at.astimezone(UTC)
        created = states = 0
        revision = deployed_revision()
        with self._factory.begin() as session:
            evaluations = (
                session.execute(text(_MATURATION_CANDIDATES_SQL)).mappings().all()
            )
            completed: tuple[date, ...] | None = None
            for evaluation in evaluations:
                if (
                    evaluation["status"] in SETUP_QUALIFIED_STATUSES
                    and evaluation_only_effective(evaluation["signal_session"])
                ):
                    if completed is None:
                        completed = tuple(session.execute(text("""
                            SELECT session_date FROM market_sessions
                            WHERE close_at <= :now ORDER BY session_date
                        """), {"now": now}).scalars().all())
                    outcomes, written = _mature_with_states(
                        session, evaluation=evaluation, now=now, revision=revision,
                        completed=completed, refresh=refresh,
                    )
                    created += outcomes
                    states += written
                else:
                    created += _mature_outcomes_only(session, evaluation=evaluation, now=now)
        return created, states

    def run_maturation_pass(
        self,
        *,
        refresh_started_at: datetime,
        pass_kind: str,
        refresh_targets: int,
        refresh_failed_targets: int,
        clock: Callable[[], datetime],
        split_source: split_reference.SplitReferenceSource | None = None,
        split_lookup_max_seconds: float = split_reference.MAX_SECONDS_PER_PASS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> MaturationPassRecord | None:
        """W-47 Part B (18.2): one post-refresh maturation pass and its pass row.

        Called only after a forward refresh that attempted every pending-outcome target.
        ``completed_session`` follows ``refresh_started_at`` (never the cycle's ``now``).
        Split lookups for symbols that need one are made first (each in its own
        transaction); the pass clock is then read and stamped on every outcome and state;
        the pass row is written in its own transaction after the maturation commit, so a
        crash in between leaves no row and the next pass repeats the idempotent work.

        The row is the cut's completion evidence, so it is withheld (None, logged) while a
        symbol that needs a state has no lookup attempt since ``completed_session`` closed,
        as when the deadline skipped it. An attempt of any outcome in any pass counts, so
        successive passes finish a list longer than one pass's time (21.2). The maturation
        itself is committed either way.
        """
        if pass_kind not in PASS_KINDS:
            raise ValueError("Unknown maturation pass kind.")
        if refresh_started_at.tzinfo is None:
            raise ValueError("refresh_started_at must be timezone-aware.")
        refresh_started_at = refresh_started_at.astimezone(UTC)
        with self._factory() as session:
            completed = session.execute(text("""
                SELECT session_date, close_at FROM market_sessions WHERE close_at <= :at
                ORDER BY session_date DESC LIMIT 1
            """), {"at": refresh_started_at}).one_or_none()
        if completed is None:
            return None
        completed_session: date = completed.session_date
        needs_at = clock().astimezone(UTC)
        retried: frozenset[object] = frozenset()
        if split_source is not None:
            retried = self._refresh_split_lookups(
                split_source, clock=clock, needs_at=needs_at,
                max_seconds=split_lookup_max_seconds, monotonic=monotonic,
            )
        pass_clock_at = max(clock().astimezone(UTC), refresh_started_at)
        outcomes, states = self._mature(
            pass_clock_at=pass_clock_at,
            refresh=PostRefreshEvidence(completed_session, retried),
        )
        # After the maturation: a symbol whose last states it wrote needs no lookup.
        with self._factory() as session:
            unattempted = [
                row["symbol"] for row in _split_lookup_needs(session, needs_at)
                if row["last_attempt"] is None or row["last_attempt"] < completed.close_at
            ]
        if unattempted:
            _LOGGER.warning(
                "MATURATION_PASS_ROW_WITHHELD completed_session=%s symbols_without_lookup=%d; "
                "outcomes=%d states=%d were stored, the next pass continues.",
                completed_session.isoformat(), len(unattempted), outcomes, states,
            )
            return None
        completed_at = max(clock().astimezone(UTC), pass_clock_at)
        record = MaturationPassRecord(
            id=uuid.uuid4(), refresh_started_at=refresh_started_at,
            completed_session=completed_session, pass_kind=pass_kind,
            criterion_id=MATURATION_CRITERION, pass_clock_at=pass_clock_at,
            completed_at=completed_at, deployed_revision=deployed_revision(),
            refresh_targets=refresh_targets, refresh_failed_targets=refresh_failed_targets,
            outcomes_written=outcomes, states_written=states,
        )
        with self._factory.begin() as session:
            session.execute(text("""
                INSERT INTO shadow_maturation_passes
                  (id, refresh_started_at, completed_session, pass_kind, criterion_id,
                   pass_clock_at, completed_at, deployed_revision, refresh_targets,
                   refresh_failed_targets, outcomes_written, states_written)
                VALUES (:id, :refresh_started_at, :completed_session, :pass_kind,
                        :criterion_id, :pass_clock_at, :completed_at, :deployed_revision,
                        :refresh_targets, :refresh_failed_targets, :outcomes_written,
                        :states_written)
            """), asdict(record))
        return record

    def _refresh_split_lookups(
        self, source: split_reference.SplitReferenceSource, *, clock: Callable[[], datetime],
        needs_at: datetime, max_seconds: float, monotonic: Callable[[], float],
    ) -> frozenset[object]:
        """At most one lookup per symbol per pass, for symbols needing a state (18.3).

        Returns the instruments whose lookup was made (whatever its outcome). One the
        deadline skipped is not among them, so it stays pending and is never exhausted;
        the least recently looked-up symbols go first, so none is skipped for good.
        """
        started = monotonic()
        with self._factory() as session:
            rows = _split_lookup_needs(session, needs_at)
        made: set[object] = set()
        for row in rows:
            if monotonic() - started > max_seconds:
                break
            split_reference.record_split_lookup(
                self._factory, symbol=row["symbol"], instrument_id=row["instrument_id"],
                source=source, clock=clock,
            )
            made.add(row["instrument_id"])
        if rows:
            _LOGGER.info(
                "SPLIT_LOOKUPS needed=%d made=%d skipped_by_deadline=%d http_requests=%s "
                "seconds=%.1f", len(rows), len(made), len(rows) - len(made),
                getattr(source, "requests_made", None), monotonic() - started,
            )
        return frozenset(made)


def _build_research_universe(
    session: Session,
    *,
    policy: Any,
    signal_session: date,
    discovery_version: str,
    assessment_version: str,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    core_buckets: tuple[tuple[str, str], ...],
) -> PaperResearchUniverse:
    """The session's deterministic universe from stored discovery (no write)."""
    parameters = {
        "signal_session": signal_session, "discovery_version": discovery_version,
        "assessment_version": assessment_version,
        "nomination_limit": policy.nomination_limit,
    }
    if policy.origin_tiers:
        _require_full_nomination_list(
            session, parameters, nomination_limit=policy.nomination_limit
        )
    coverage = session.execute(text("""
        SELECT count(*) AS nominated,
               count(*) FILTER (WHERE a.id IS NULL AND u.id IS NULL) AS pending
        FROM universe_nominations n
        JOIN universe_discovery_runs d ON d.id = n.discovery_run_id
        LEFT JOIN universe_nomination_assessments a ON a.nomination_id = n.id
          AND a.assessment_version = :assessment_version
        LEFT JOIN universe_nomination_unavailability u ON u.nomination_id = n.id
          AND u.assessment_version = :assessment_version
        WHERE d.signal_session = :signal_session
          AND d.discovery_version = :discovery_version AND d.complete = true
          AND n.liquidity_rank <= :nomination_limit
    """), parameters).mappings().one()
    if coverage["pending"]:
        raise ValueError("Paper universe processing still has pending nominations.")
    unavailable_rows = session.execute(text("""
        SELECT u.nomination_id, u.symbol, u.status AS reason, u.http_status,
               u.observed_at, u.assessment_version, u.provider, u.endpoint
        FROM universe_nomination_unavailability u
        JOIN universe_nominations n ON n.id = u.nomination_id
        JOIN universe_discovery_runs d ON d.id = n.discovery_run_id
        WHERE d.signal_session = :signal_session
          AND d.discovery_version = :discovery_version
          AND d.complete = true AND u.assessment_version = :assessment_version
          AND n.liquidity_rank <= :nomination_limit
        ORDER BY n.liquidity_rank, n.symbol
    """), parameters).mappings().all()
    unavailable = tuple({
        **dict(row), "nomination_id": str(row["nomination_id"]),
        "observed_at": row["observed_at"].isoformat(),
    } for row in unavailable_rows)
    rows = (
        session.execute(
            text(
                """
                SELECT nomination.id AS nomination_id,
                       assessment.id AS assessment_id,
                       nomination.symbol, nomination.liquidity_rank
                FROM universe_nominations nomination
                JOIN universe_discovery_runs run
                  ON run.id = nomination.discovery_run_id
                JOIN universe_nomination_assessments assessment
                  ON assessment.nomination_id = nomination.id
                 AND assessment.assessment_version = :assessment_version
                WHERE run.signal_session = :signal_session
                  AND run.discovery_version = :discovery_version
                  AND run.complete = true
                  AND assessment.complete = true
                  AND assessment.eligible = true
                  AND assessment.status = 'ELIGIBLE_FOR_MANIFEST_REVIEW'
                  AND assessment.executable = false
                  AND nomination.liquidity_rank <= :nomination_limit
                ORDER BY nomination.liquidity_rank, nomination.symbol
                LIMIT :nomination_limit
                """
            ),
            parameters,
        )
        .mappings()
        .all()
    )
    candidates = tuple(
        EligibleDynamicCandidate(
            nomination_id=row["nomination_id"],
            assessment_id=row["assessment_id"],
            symbol=row["symbol"],
            liquidity_rank=row["liquidity_rank"],
        )
        for row in rows
    )
    universe = build_paper_research_universe(
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        core_symbols=core_symbols,
        core_buckets=core_buckets,
        dynamic_candidates=candidates,
        unavailable_nominations=unavailable,
        nomination_count=coverage["nominated"],
        policy=policy,
    )
    return universe


_MATURATION_CANDIDATES_SQL = """
    SELECT evaluation.id AS evaluation_id,
           evaluation.instrument_id,
           evaluation.signal_session,
           evaluation.status,
           signal_bar.close AS signal_close,
           signal_bar.raw_content_hash AS signal_bar_hash,
           signal_bar.ingested_at AS signal_bar_ingested_at
    FROM strategy_evaluations evaluation
    JOIN daily_bars signal_bar
      ON signal_bar.instrument_id = evaluation.instrument_id
     AND signal_bar.session_date = evaluation.signal_session
     AND signal_bar.provider = 'massive'
     AND signal_bar.adjustment_basis =
         'split-adjusted-dividend-unadjusted'
     AND signal_bar.quality_status = 'VALID'
     AND signal_bar.is_complete = true
    WHERE evaluation.status IN
          ('ACCEPTED', 'REJECTED', 'CAPACITY_SKIPPED', 'ENTRY_AUTHORITY_DISABLED')
      AND (SELECT count(*) FROM (
             SELECT outcome.horizon_sessions
             FROM shadow_candidate_outcomes outcome
             WHERE outcome.evaluation_id = evaluation.id
             UNION
             SELECT state.horizon_sessions
             FROM shadow_candidate_outcome_states state
             WHERE state.evaluation_id = evaluation.id) AS covered) < 4
    ORDER BY evaluation.signal_session, evaluation.id
"""

# Symbols with a Part B setup-qualified evaluation still needing a state, whose first
# horizon session has closed, and without a verified lookup retrieved at or after the close
# of the latest completed session (section 23.2; a New York date alone is not enough).
_SPLIT_LOOKUP_NEEDS_SQL = """
    SELECT instrument.symbol, evaluation.instrument_id,
           (SELECT max(lookup.retrieved_at) FROM split_reference_lookups lookup
            WHERE lookup.instrument_id = evaluation.instrument_id) AS last_attempt
    FROM strategy_evaluations evaluation
    JOIN instruments instrument ON instrument.id = evaluation.instrument_id
    WHERE evaluation.status = ANY(:statuses)
      AND evaluation.signal_session >= :effective
      AND (SELECT count(*) FROM shadow_candidate_outcome_states state
           WHERE state.evaluation_id = evaluation.id) < 4
      AND EXISTS (SELECT 1 FROM market_sessions market
                  WHERE market.session_date > evaluation.signal_session
                    AND market.close_at <= :now)
      AND NOT EXISTS (SELECT 1 FROM split_reference_lookups lookup
                      WHERE lookup.instrument_id = evaluation.instrument_id
                        AND lookup.outcome = 'OK' AND lookup.all_pages_read
                        AND lookup.empty_contract_established
                        AND lookup.retrieved_at >= (
                          SELECT max(market.close_at) FROM market_sessions market
                          WHERE market.close_at <= :now))
    GROUP BY instrument.symbol, evaluation.instrument_id
    ORDER BY last_attempt NULLS FIRST, instrument.symbol
"""


def _split_lookup_needs(session: Session, at: datetime) -> Sequence[Mapping[Any, Any]]:
    """Symbols needing a split lookup at ``at``, the least recently looked-up first."""
    import swing_trading_assistant.evaluation_only as evaluation_only_module

    return session.execute(text(_SPLIT_LOOKUP_NEEDS_SQL), {
        "statuses": list(SETUP_QUALIFIED_STATUSES), "now": at,
        # Only Part B evaluations need a state: an earlier evaluation of the same
        # symbol never gets one and must not hide the symbol (fix round 1, item 1).
        "effective": evaluation_only_module.EVALUATION_ONLY_EFFECTIVE_SESSION,
    }).mappings().all()


@dataclass(frozen=True, slots=True)
class MaturationPassRecord:
    """One ``shadow_maturation_passes`` row (18.2)."""

    id: uuid.UUID
    refresh_started_at: datetime
    completed_session: date
    pass_kind: str
    criterion_id: str
    pass_clock_at: datetime
    completed_at: datetime
    deployed_revision: str | None
    refresh_targets: int
    refresh_failed_targets: int
    outcomes_written: int
    states_written: int


def _mature_outcomes_only(
    session: Session, *, evaluation: Mapping[Any, Any], now: datetime,
) -> int:
    """The pre-Part-B maturation of one evaluation, unchanged (no state row)."""
    created = 0
    future_rows = (
        session.execute(
            text(
                """
            SELECT market.session_date, bar.high, bar.low, bar.close,
                   bar.raw_content_hash
            FROM market_sessions market
            LEFT JOIN daily_bars bar
              ON bar.instrument_id = :instrument_id
             AND bar.session_date = market.session_date
             AND bar.provider = 'massive'
             AND bar.adjustment_basis =
                 'split-adjusted-dividend-unadjusted'
             AND bar.quality_status = 'VALID'
             AND bar.is_complete = true
            WHERE market.session_date > :signal_session
            ORDER BY market.session_date
            LIMIT 10
            """
            ),
            {
                "instrument_id": evaluation["instrument_id"],
                "signal_session": evaluation["signal_session"],
            },
        )
        .mappings()
        .all()
    )
    complete_rows = []
    for row in future_rows:
        if any(row[field] is None for field in ("high", "low", "close")):
            break
        complete_rows.append(row)
    future_bars = tuple(
        DailyBar(
            row["session_date"],
            row["close"],
            row["high"],
            row["low"],
            row["close"],
            Decimal("0"),
        )
        for row in complete_rows
    )
    for horizon in SHADOW_OUTCOME_HORIZONS:
        if len(future_bars) < horizon:
            continue
        metrics = calculate_shadow_outcome(
            signal_session=evaluation["signal_session"],
            signal_close=evaluation["signal_close"],
            future_bars=future_bars,
            horizon_sessions=horizon,
        )
        source_bar_hashes = [
            str(evaluation["signal_bar_hash"]),
            *(str(row["raw_content_hash"]) for row in complete_rows[:horizon]),
        ]
        outcome_value = {
            "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
            "evaluation_id": str(evaluation["evaluation_id"]),
            "horizon_sessions": horizon,
            "signal_session": metrics.signal_session.isoformat(),
            "observed_through_session": (metrics.observed_through_session.isoformat()),
            "signal_close": str(metrics.signal_close),
            "horizon_close": str(metrics.horizon_close),
            "maximum_high": str(metrics.maximum_high),
            "minimum_low": str(metrics.minimum_low),
            "close_return": str(metrics.close_return),
            "max_favorable_excursion": str(metrics.max_favorable_excursion),
            "max_adverse_excursion": str(metrics.max_adverse_excursion),
            "source_bar_hashes": source_bar_hashes,
        }
        outcome_hash = _hash_json(outcome_value)
        outcome_id = _id(f"shadow-outcome:{outcome_hash}")
        inserted = session.execute(
            text(
                """
                INSERT INTO shadow_candidate_outcomes
                  (id, evaluation_id, horizon_sessions, basis,
                   signal_session, observed_through_session,
                   signal_close, horizon_close, maximum_high,
                   minimum_low, close_return,
                   max_favorable_excursion, max_adverse_excursion,
                   source_bar_hashes, outcome_hash, created_at)
                VALUES
                  (:id, :evaluation_id, :horizon_sessions, :basis,
                   :signal_session, :observed_through_session,
                   :signal_close, :horizon_close, :maximum_high,
                   :minimum_low, :close_return,
                   :max_favorable_excursion, :max_adverse_excursion,
                   CAST(:source_bar_hashes AS jsonb), :outcome_hash,
                   :created_at)
                ON CONFLICT (evaluation_id, horizon_sessions) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": outcome_id,
                "evaluation_id": evaluation["evaluation_id"],
                "horizon_sessions": horizon,
                "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
                "signal_session": metrics.signal_session,
                "observed_through_session": (metrics.observed_through_session),
                "signal_close": metrics.signal_close,
                "horizon_close": metrics.horizon_close,
                "maximum_high": metrics.maximum_high,
                "minimum_low": metrics.minimum_low,
                "close_return": metrics.close_return,
                "max_favorable_excursion": (metrics.max_favorable_excursion),
                "max_adverse_excursion": metrics.max_adverse_excursion,
                "source_bar_hashes": _json(source_bar_hashes),
                "outcome_hash": outcome_hash,
                "created_at": now,
            },
        ).scalar_one_or_none()
        if inserted is None:
            continue
        created += 1
        _append_audit(
            session,
            action="SHADOW_CANDIDATE_OUTCOME_MATURED",
            entity_type="shadow_candidate_outcome",
            entity_id=outcome_id,
            idempotency_key=f"shadow-outcome:{outcome_hash}",
            data={
                "evaluation_id": str(evaluation["evaluation_id"]),
                "horizon_sessions": horizon,
                "outcome_hash": outcome_hash,
            },
            occurred_at=now,
        )
    return created


def _insert_outcome(
    session: Session,
    *,
    evaluation: Mapping[Any, Any],
    horizon: int,
    future_bars: tuple[DailyBar, ...],
    source_bar_hashes: list[str],
    now: datetime,
) -> uuid.UUID | None:
    """Insert one outcome row exactly as the pre-Part-B pass does; None if it exists."""
    metrics = calculate_shadow_outcome(
        signal_session=evaluation["signal_session"],
        signal_close=evaluation["signal_close"],
        future_bars=future_bars,
        horizon_sessions=horizon,
    )
    outcome_value = {
        "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
        "evaluation_id": str(evaluation["evaluation_id"]),
        "horizon_sessions": horizon,
        "signal_session": metrics.signal_session.isoformat(),
        "observed_through_session": (metrics.observed_through_session.isoformat()),
        "signal_close": str(metrics.signal_close),
        "horizon_close": str(metrics.horizon_close),
        "maximum_high": str(metrics.maximum_high),
        "minimum_low": str(metrics.minimum_low),
        "close_return": str(metrics.close_return),
        "max_favorable_excursion": str(metrics.max_favorable_excursion),
        "max_adverse_excursion": str(metrics.max_adverse_excursion),
        "source_bar_hashes": source_bar_hashes,
    }
    outcome_hash = _hash_json(outcome_value)
    outcome_id = _id(f"shadow-outcome:{outcome_hash}")
    inserted = session.execute(
        text(
            """
            INSERT INTO shadow_candidate_outcomes
              (id, evaluation_id, horizon_sessions, basis,
               signal_session, observed_through_session,
               signal_close, horizon_close, maximum_high,
               minimum_low, close_return,
               max_favorable_excursion, max_adverse_excursion,
               source_bar_hashes, outcome_hash, created_at)
            VALUES
              (:id, :evaluation_id, :horizon_sessions, :basis,
               :signal_session, :observed_through_session,
               :signal_close, :horizon_close, :maximum_high,
               :minimum_low, :close_return,
               :max_favorable_excursion, :max_adverse_excursion,
               CAST(:source_bar_hashes AS jsonb), :outcome_hash,
               :created_at)
            ON CONFLICT (evaluation_id, horizon_sessions) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": outcome_id,
            "evaluation_id": evaluation["evaluation_id"],
            "horizon_sessions": horizon,
            "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
            "signal_session": metrics.signal_session,
            "observed_through_session": (metrics.observed_through_session),
            "signal_close": metrics.signal_close,
            "horizon_close": metrics.horizon_close,
            "maximum_high": metrics.maximum_high,
            "minimum_low": metrics.minimum_low,
            "close_return": metrics.close_return,
            "max_favorable_excursion": (metrics.max_favorable_excursion),
            "max_adverse_excursion": metrics.max_adverse_excursion,
            "source_bar_hashes": _json(source_bar_hashes),
            "outcome_hash": outcome_hash,
            "created_at": now,
        },
    ).scalar_one_or_none()
    if inserted is None:
        return None
    _append_audit(
        session,
        action="SHADOW_CANDIDATE_OUTCOME_MATURED",
        entity_type="shadow_candidate_outcome",
        entity_id=outcome_id,
        idempotency_key=f"shadow-outcome:{outcome_hash}",
        data={
            "evaluation_id": str(evaluation["evaluation_id"]),
            "horizon_sessions": horizon,
            "outcome_hash": outcome_hash,
        },
        occurred_at=now,
    )
    return outcome_id


def _mature_with_states(
    session: Session,
    *,
    evaluation: Mapping[Any, Any],
    now: datetime,
    revision: str | None,
    completed: tuple[date, ...],
    refresh: PostRefreshEvidence | None,
) -> tuple[int, int]:
    """W-47 Part B (B-4, 14.1 item 3, 18.4-18.6): outcomes with their terminal states.

    One row per (evaluation, horizon), written once: MATURED with its outcome in this
    transaction, or terminally UNAVAILABLE without one. While a lookup is retried or a
    horizon bar is missing before the export cut, nothing is written (still immature).
    Those two end only after the refresh (``refresh``; 20.8.2 item 2): a bar the cycle's
    refresh has yet to fetch, or a lookup it has yet to retry, is never given up first.
    """
    evaluation_id = evaluation["evaluation_id"]
    instrument_id = evaluation["instrument_id"]
    signal_session = evaluation["signal_session"]
    covered = set(session.execute(text("""
        SELECT horizon_sessions FROM shadow_candidate_outcomes WHERE evaluation_id = :id
        UNION
        SELECT horizon_sessions FROM shadow_candidate_outcome_states WHERE evaluation_id = :id
    """), {"id": evaluation_id}).scalars().all())
    future_rows = session.execute(text("""
        SELECT market.session_date, market.close_at, bar.high, bar.low, bar.close,
               bar.raw_content_hash, bar.ingested_at
        FROM market_sessions market
        LEFT JOIN daily_bars bar
          ON bar.instrument_id = :instrument_id
         AND bar.session_date = market.session_date
         AND bar.provider = 'massive'
         AND bar.adjustment_basis = 'split-adjusted-dividend-unadjusted'
         AND bar.quality_status = 'VALID'
         AND bar.is_complete = true
        WHERE market.session_date > :signal_session
        ORDER BY market.session_date
        LIMIT 10
    """), {"instrument_id": instrument_id, "signal_session": signal_session}).mappings().all()
    complete_rows = []
    for row in future_rows:
        if any(row[field] is None for field in ("high", "low", "close")):
            break
        complete_rows.append(row)
    clock_date = new_york_date(now)
    outcomes = states = 0
    revisions: dict[date, list[BarVersion]] | None = None
    originals: dict[date, BarVersion] | None = None
    for horizon in SHADOW_OUTCOME_HORIZONS:
        if horizon in covered:
            continue
        if len(future_rows) < horizon:
            continue  # the calendar does not reach the horizon yet: immature
        horizon_session = future_rows[horizon - 1]["session_date"]
        if len(complete_rows) < horizon:
            if refresh is not None and missing_horizon_bar_terminal(
                horizon_session=horizon_session, completed_session=refresh.completed_session,
            ):
                states += _insert_state(
                    session, evaluation_id=evaluation_id, horizon=horizon,
                    outcome_id=None, state=UNAVAILABLE, reason=MISSING_HORIZON_BAR,
                    lookup=None, values={}, revision=revision, now=now,
                )
            continue
        window = complete_rows[:horizon]
        stored_at = [
            evaluation["signal_bar_ingested_at"], *(row["ingested_at"] for row in window)
        ]
        first_from, first_through = first_stored_dates(stored_at)
        if first_through > clock_date:
            # 18.4 guard: cannot happen when the clock is read after the refresh.
            _LOGGER.warning(
                "OUTCOME_STATE_DEFERRED_CHRONOLOGY evaluation=%s horizon=%d", evaluation_id,
                horizon,
            )
            continue
        required = required_coverage_through(horizon_session, first_through)
        horizon_close_at, last_stored_at = future_rows[horizon - 1]["close_at"], max(stored_at)
        decision = decide_state(
            signal_session=signal_session, horizon_session=horizon_session,
            bars_first_stored_from=first_from, bars_first_stored_through=first_through,
            horizon_close_at=horizon_close_at, bars_last_stored_at=last_stored_at,
            covering_lookup=split_reference.covering_lookup(
                session, instrument_id=instrument_id, required_through=required,
                retrieved_from=required_retrieval_from(horizon_close_at, last_stored_at)),
            latest_lookup=split_reference.latest_lookup(session, instrument_id=instrument_id),
            listing_lookups=split_reference.listing_lookups(
                session, instrument_id=instrument_id, required_through=required),
            completed_sessions_after_horizon=sum(day > horizon_session for day in completed),
            lookup_retried=refresh is not None and instrument_id in refresh.lookups_retried,
        )
        if decision.state is None:
            continue
        if revisions is None or originals is None:
            originals, revisions = _window_versions(
                session, instrument_id=instrument_id, signal_session=signal_session,
                through=future_rows[-1]["session_date"],
            )
        window_dates = [signal_session, *(row["session_date"] for row in window)]
        source_bar_hashes = [
            str(evaluation["signal_bar_hash"]), *(str(row["raw_content_hash"]) for row in window)
        ]
        lineage, _skipped = signal_bar_lineage(
            originals[signal_session], revisions.get(signal_session, []), evidence_cutoff=now,
        )
        values = {
            "bars_first_stored_from": first_from,
            "bars_first_stored_through": first_through,
            "required_coverage_through": required,
            "source_bar_hashes": source_bar_hashes,
            "signal_bar_lineage_hashes": list(lineage),
            "close_revision_count": close_revision_count(
                [originals[day] for day in window_dates],
                [revisions.get(day, []) for day in window_dates],
                evidence_cutoff=now,
            ),
            "adjustment_vintage_verified": decision.adjustment_vintage_verified,
        }
        outcome_id = None
        if decision.state == MATURED:
            future_bars = tuple(
                DailyBar(row["session_date"], row["close"], row["high"], row["low"],
                         row["close"], Decimal("0"))
                for row in window
            )
            outcome_id = _insert_outcome(
                session, evaluation=evaluation, horizon=horizon, future_bars=future_bars,
                source_bar_hashes=source_bar_hashes, now=now,
            )
            if outcome_id is None:
                continue
            outcomes += 1
        states += _insert_state(
            session, evaluation_id=evaluation_id, horizon=horizon, outcome_id=outcome_id,
            state=decision.state, reason=decision.reason, lookup=decision.lookup,
            values=values, revision=revision, now=now,
        )
    return outcomes, states


def _window_versions(
    session: Session, *, instrument_id: uuid.UUID, signal_session: date, through: date,
) -> tuple[dict[date, BarVersion], dict[date, list[BarVersion]]]:
    """Every stored bar's original and its revisions from the signal session on."""
    originals = {
        row["session_date"]: BarVersion(row["close"], str(row["raw_content_hash"]), None)
        for row in session.execute(text("""
            SELECT session_date, close, raw_content_hash FROM daily_bars
            WHERE instrument_id = :instrument_id AND provider = 'massive'
              AND adjustment_basis = 'split-adjusted-dividend-unadjusted'
              AND session_date BETWEEN :start AND :end
        """), {"instrument_id": instrument_id, "start": signal_session, "end": through})
        .mappings()
    }
    revisions: dict[date, list[BarVersion]] = {}
    for row in session.execute(text("""
        SELECT session_date, close, raw_content_hash, observed_at, id FROM daily_bar_revisions
        WHERE instrument_id = :instrument_id AND provider = 'massive'
          AND adjustment_basis = 'split-adjusted-dividend-unadjusted'
          AND session_date BETWEEN :start AND :end
        ORDER BY observed_at, id
    """), {"instrument_id": instrument_id, "start": signal_session, "end": through}).mappings():
        revisions.setdefault(row["session_date"], []).append(BarVersion(
            row["close"], str(row["raw_content_hash"]), row["observed_at"], str(row["id"]),
        ))
    return originals, revisions


def _insert_state(
    session: Session,
    *,
    evaluation_id: uuid.UUID,
    horizon: int,
    outcome_id: uuid.UUID | None,
    state: str,
    reason: str | None,
    lookup: SplitLookupEvidence | None,
    values: Mapping[str, Any],
    revision: str | None,
    now: datetime,
) -> int:
    inserted = session.execute(text("""
        INSERT INTO shadow_candidate_outcome_states
          (id, evaluation_id, horizon_sessions, outcome_id, state, reason, adjustment_basis,
           split_lookup_id, split_lookup_verified, split_coverage_scope, split_coverage_from,
           split_coverage_through, bars_first_stored_from, bars_first_stored_through,
           required_coverage_through, adjustment_vintage_verified, source_bar_hashes,
           signal_bar_lineage_hashes, close_revision_count, evidence_cutoff,
           deployed_revision_at_materialisation, recorded_at)
        VALUES (:id, :evaluation_id, :horizon, :outcome_id, :state, :reason, :basis,
                :lookup_id, :lookup_verified, :scope, NULL, :through, :first_from,
                :first_through, :required, :vintage, CAST(:source AS jsonb),
                CAST(:lineage AS jsonb), :revisions, :cutoff, :revision, :recorded_at)
        ON CONFLICT (evaluation_id, horizon_sessions) DO NOTHING
        RETURNING id
    """), {
        "id": _id(f"shadow-outcome-state:{evaluation_id}:{horizon}"),
        "evaluation_id": evaluation_id, "horizon": horizon, "outcome_id": outcome_id,
        "state": state, "reason": reason,
        "basis": REGISTERED_ADJUSTMENT_BASIS if values else None,
        "lookup_id": None if lookup is None else lookup.id,
        "lookup_verified": None if lookup is None else lookup.verified,
        "scope": None if lookup is None or not lookup.verified else lookup.coverage_scope,
        "through": None if lookup is None or not lookup.verified else lookup.coverage_through,
        "first_from": values.get("bars_first_stored_from"),
        "first_through": values.get("bars_first_stored_through"),
        "required": values.get("required_coverage_through"),
        "vintage": values.get("adjustment_vintage_verified"),
        "source": None if "source_bar_hashes" not in values else _json(values["source_bar_hashes"]),
        "lineage": (
            None if "signal_bar_lineage_hashes" not in values
            else _json(values["signal_bar_lineage_hashes"])
        ),
        "revisions": values.get("close_revision_count"),
        "cutoff": now if values else None,
        "revision": revision,
        "recorded_at": now,
    }).scalar_one_or_none()
    return int(inserted is not None)


def _store_sessions(
    session: Session, sessions: tuple[MarketSession, ...], ingested_at: datetime
) -> None:
    for market_session in sessions:
        session.execute(
            text(
                """
                INSERT INTO market_sessions
                  (session_date, open_at, close_at, source, calendar_version, ingested_at)
                VALUES (:session_date, :open_at, :close_at, :source, :version, :ingested_at)
                ON CONFLICT (session_date) DO UPDATE SET
                  open_at = EXCLUDED.open_at,
                  close_at = EXCLUDED.close_at,
                  source = EXCLUDED.source,
                  calendar_version = EXCLUDED.calendar_version,
                  ingested_at = EXCLUDED.ingested_at
                """
            ),
            {
                "session_date": market_session.session_date,
                "open_at": market_session.open_at,
                "close_at": market_session.close_at,
                "source": market_session.source,
                "version": market_session.calendar_version,
                "ingested_at": ingested_at,
            },
        )


def _store_bars(
    session: Session,
    instrument_id: uuid.UUID,
    payload_id: uuid.UUID,
    bars: tuple[NormalizedDailyBar, ...],
) -> BarStoreResult:
    revised_sessions: list[str] = []
    for normalized in bars:
        existing = _load_stored_bar(session, instrument_id, normalized)
        if existing is not None:
            outcome = _handle_existing_bar(session, instrument_id, payload_id, normalized, existing)
            if outcome == "CONFLICT":
                return BarStoreResult(normalized.bar.session.isoformat())
            if outcome == "REVISED":
                revised_sessions.append(normalized.bar.session.isoformat())
            continue
        inserted_hash = session.execute(
            text(
                """
                INSERT INTO daily_bars
                  (id, instrument_id, session_date, open, high, low, close, volume,
                   provider, adjustment_basis, provider_timestamp, ingested_at,
                   raw_content_hash, raw_payload_id, quality_status, is_complete)
                VALUES (:id, :instrument_id, :session_date, :open, :high, :low, :close,
                        :volume, :provider, :adjustment_basis, :provider_timestamp,
                        :ingested_at, :raw_content_hash, :raw_payload_id, 'VALID', true)
                ON CONFLICT (instrument_id, session_date, provider, adjustment_basis)
                DO NOTHING
                RETURNING raw_content_hash
                """
            ),
            {
                "id": _id(
                    f"bar:{instrument_id}:{normalized.bar.session}:{normalized.provider}:"
                    f"{normalized.adjustment_basis}"
                ),
                "instrument_id": instrument_id,
                "session_date": normalized.bar.session,
                "open": normalized.bar.open,
                "high": normalized.bar.high,
                "low": normalized.bar.low,
                "close": normalized.bar.close,
                "volume": normalized.bar.volume,
                "provider": normalized.provider,
                "adjustment_basis": normalized.adjustment_basis,
                "provider_timestamp": normalized.provider_timestamp,
                "ingested_at": normalized.ingested_at,
                "raw_content_hash": normalized.raw_content_hash,
                "raw_payload_id": payload_id,
            },
        ).scalar_one_or_none()
        if inserted_hash is None:
            concurrent = _load_stored_bar(session, instrument_id, normalized)
            if concurrent is None:
                return BarStoreResult(normalized.bar.session.isoformat())
            outcome = _handle_existing_bar(
                session, instrument_id, payload_id, normalized, concurrent
            )
            if outcome == "CONFLICT":
                return BarStoreResult(normalized.bar.session.isoformat())
            if outcome == "REVISED":
                revised_sessions.append(normalized.bar.session.isoformat())
    return BarStoreResult(revised_sessions=tuple(revised_sessions))


def _load_stored_bar(
    session: Session,
    instrument_id: uuid.UUID,
    normalized: NormalizedDailyBar,
) -> dict[str, Any] | None:
    row = (
        session.execute(
            text(
                """
            SELECT open, high, low, close, volume, provider_timestamp,
                   raw_content_hash, quality_status, is_complete
            FROM daily_bars
            WHERE instrument_id = :instrument_id AND session_date = :session_date
              AND provider = :provider AND adjustment_basis = :adjustment_basis
            """
            ),
            {
                "instrument_id": instrument_id,
                "session_date": normalized.bar.session,
                "provider": normalized.provider,
                "adjustment_basis": normalized.adjustment_basis,
            },
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _handle_existing_bar(
    session: Session,
    instrument_id: uuid.UUID,
    payload_id: uuid.UUID,
    normalized: NormalizedDailyBar,
    existing: dict[str, Any],
) -> str:
    existing_hash = str(existing["raw_content_hash"])
    if (
        len(existing_hash) != 64
        or any(character not in "0123456789abcdef" for character in existing_hash)
        or existing["quality_status"] != "VALID"
        or existing["is_complete"] is not True
    ):
        return "CONFLICT"
    facts_match = (
        existing["open"]
        == normalized.bar.open.quantize(PRICE_STORAGE_QUANTUM, rounding=ROUND_HALF_UP)
        and existing["high"]
        == normalized.bar.high.quantize(PRICE_STORAGE_QUANTUM, rounding=ROUND_HALF_UP)
        and existing["low"]
        == normalized.bar.low.quantize(PRICE_STORAGE_QUANTUM, rounding=ROUND_HALF_UP)
        and existing["close"]
        == normalized.bar.close.quantize(PRICE_STORAGE_QUANTUM, rounding=ROUND_HALF_UP)
        and existing["volume"]
        == normalized.bar.volume.quantize(VOLUME_STORAGE_QUANTUM, rounding=ROUND_HALF_UP)
        and existing["provider_timestamp"] == normalized.provider_timestamp
    )
    if existing_hash == normalized.raw_content_hash:
        return "MATCH" if facts_match else "CONFLICT"
    inserted_revision = session.execute(
        text(
            """
            INSERT INTO daily_bar_revisions
              (id, instrument_id, session_date, open, high, low, close, volume,
               provider, adjustment_basis, provider_timestamp, observed_at,
               raw_content_hash, raw_payload_id)
            VALUES (:id, :instrument_id, :session_date, :open, :high, :low, :close,
                    :volume, :provider, :adjustment_basis, :provider_timestamp,
                    :observed_at, :raw_content_hash, :raw_payload_id)
            ON CONFLICT
              (instrument_id, session_date, provider, adjustment_basis, raw_content_hash)
            DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": _id(
                f"bar-revision:{instrument_id}:{normalized.bar.session}:"
                f"{normalized.provider}:{normalized.adjustment_basis}:"
                f"{normalized.raw_content_hash}"
            ),
            "instrument_id": instrument_id,
            "session_date": normalized.bar.session,
            "open": normalized.bar.open,
            "high": normalized.bar.high,
            "low": normalized.bar.low,
            "close": normalized.bar.close,
            "volume": normalized.bar.volume,
            "provider": normalized.provider,
            "adjustment_basis": normalized.adjustment_basis,
            "provider_timestamp": normalized.provider_timestamp,
            "observed_at": normalized.ingested_at,
            "raw_content_hash": normalized.raw_content_hash,
            "raw_payload_id": payload_id,
        },
    ).scalar_one_or_none()
    return "REVISED" if inserted_revision is not None else "MATCH"


def _audit_bar_revisions(
    session: Session,
    *,
    symbol: str,
    instrument_id: uuid.UUID,
    sessions: tuple[str, ...],
    occurred_at: datetime,
) -> None:
    for session_date in sessions:
        _append_audit(
            session,
            action="DAILY_BAR_REVISION_OBSERVED",
            entity_type="instrument",
            entity_id=instrument_id,
            idempotency_key=f"bar-revision:{symbol}:{session_date}:{occurred_at.isoformat()}",
            data={"symbol": symbol, "session": session_date},
            occurred_at=occurred_at,
        )


def _sector_classification_from_row(row: Any) -> SectorClassification:
    conflicts = row["conflict_sectors"]
    if not isinstance(conflicts, list):
        raise ValueError("Stored sector conflict list is invalid.")
    return SectorClassification(
        symbol=str(row["symbol"]),
        legacy_bucket=str(row["legacy_bucket"]),
        canonical_sector=(
            None if row["canonical_sector"] is None else str(row["canonical_sector"])
        ),
        status=str(row["status"]),
        source_sha256=None if row["source_sha256"] is None else str(row["source_sha256"]),
        fetch_date=row["fetch_date"],
        conflict_sectors=tuple(str(item) for item in conflicts),
        classified_session=row["classified_session"],
    )


def _load_sector_classification(
    session: Session, *, signal_session: date
) -> dict[str, SectorClassification] | None:
    run = session.execute(
        text(
            "SELECT id, member_count FROM sector_classification_runs "
            "WHERE signal_session = :signal_session"
        ),
        {"signal_session": signal_session},
    ).mappings().one_or_none()
    if run is None:
        return None
    rows = session.execute(
        text("SELECT * FROM sector_classifications WHERE run_id = :run_id ORDER BY symbol"),
        {"run_id": run["id"]},
    ).mappings().all()
    if len(rows) != int(run["member_count"]):
        raise ValueError("Frozen sector classification is incomplete.")
    return {str(row["symbol"]): _sector_classification_from_row(row) for row in rows}


def _archive_holdings_file(
    session: Session, item: SectorHoldingsFile, recorded_at: datetime
) -> uuid.UUID:
    """Archive one issuer file in the provider-evidence store and register it."""
    if hashlib.sha256(item.content).hexdigest() != item.sha256:
        raise ValueError("Holdings file content does not match its sha256.")
    envelope = {
        "request": {"etf": item.etf, "url": item.source_url},
        "response": {
            "content_sha256": item.sha256,
            "content_base64": base64.b64encode(item.content).decode("ascii"),
            "byte_size": len(item.content),
            "fetched_at": item.fetched_at.isoformat(),
        },
    }
    payload_hash = _hash_json(envelope)
    payload_id = _id(f"raw:ssga:{payload_hash}")
    session.execute(
        text(
            """
            INSERT INTO raw_provider_payloads
              (id, provider, endpoint, content_hash, retrieved_at, payload)
            VALUES (:id, 'ssga', :endpoint, :content_hash, :retrieved_at,
                    CAST(:payload AS jsonb))
            ON CONFLICT (provider, content_hash) DO NOTHING
            """
        ),
        {
            "id": payload_id,
            "endpoint": item.source_url.removeprefix(SPDR_HOLDINGS_BASE_URL),
            "content_hash": payload_hash,
            "retrieved_at": item.fetched_at.astimezone(UTC),
            "payload": _json(envelope),
        },
    )
    stored_payload: uuid.UUID = session.execute(
        text(
            "SELECT id FROM raw_provider_payloads "
            "WHERE provider = 'ssga' AND content_hash = :content_hash"
        ),
        {"content_hash": payload_hash},
    ).scalar_one()
    file_id = _id(f"sector-holdings:{item.etf}:{item.sha256}:{item.fetch_date.isoformat()}")
    session.execute(
        text(
            """
            INSERT INTO sector_holdings_files
              (id, etf, source_url, fetched_at, fetch_date, as_of_date, content_sha256,
               byte_size, member_count, members, raw_payload_id, policy_version)
            VALUES (:id, :etf, :source_url, :fetched_at, :fetch_date, :as_of_date,
                    :content_sha256, :byte_size, :member_count, CAST(:members AS jsonb),
                    :raw_payload_id, :policy_version)
            ON CONFLICT (etf, content_sha256, fetch_date) DO NOTHING
            """
        ),
        {
            "id": file_id,
            "etf": item.etf,
            "source_url": item.source_url,
            "fetched_at": item.fetched_at.astimezone(UTC),
            "fetch_date": item.fetch_date,
            "as_of_date": item.as_of_date,
            "content_sha256": item.sha256,
            "byte_size": len(item.content),
            "member_count": len(item.members),
            "members": _json(sorted(item.members)),
            "raw_payload_id": stored_payload,
            "policy_version": SECTOR_CLASSIFICATION_POLICY,
        },
    )
    return file_id


def _holdings_policy_record(
    session: Session,
    *,
    signal_session: date,
    held_symbols: frozenset[str],
    candidates: tuple[tuple[PaperTradePlan, PortfolioPolicyEvidence], ...],
    candidate_sectors: Mapping[str, str | None] | None = None,
) -> dict[str, object]:
    portfolio_id = session.execute(
        text("SELECT id FROM portfolios WHERE portfolio_key = 'CHAMPION_PAPER'")
    ).scalar_one_or_none()
    commitment = None
    if portfolio_id is not None:
        try:
            commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
        except (PersistenceConflict, KeyError, TypeError, ValueError, ArithmeticError):
            # Unverifiable holdings block nothing here; the claim still decides.
            commitment = None
    complete = commitment is not None and commitment.complete
    blocked: dict[str, list[str]] = {}
    if commitment is not None and complete:
        for plan, evidence in candidates:
            if plan.symbol in held_symbols:
                continue
            reasons = entry_portfolio_policy_reasons(
                plan=plan,
                commitment=commitment,
                candidate_policy_evidence=evidence,
                candidate_sector=(
                    None if candidate_sectors is None else candidate_sectors.get(plan.symbol)
                ),
            )
            if reasons:
                blocked[plan.symbol] = list(reasons)
    record: dict[str, object] = {
        "signal_session": signal_session.isoformat(),
        "policy_version": CHAMPION_PORTFOLIO_POLICY_VERSION,
        "commitment_complete": complete,
        "commitment_snapshot_hash": None if commitment is None else commitment.snapshot_hash,
        "active_symbols": [] if commitment is None else sorted(commitment.symbols),
        "held_symbols": sorted(held_symbols),
        "assessed_symbols": sorted(plan.symbol for plan, _ in candidates),
        "blocked": blocked,
    }
    if candidate_sectors is not None:
        # Sector-policy sessions only, so legacy frozen records are unchanged.
        record["candidate_sectors"] = {
            plan.symbol: candidate_sectors.get(plan.symbol) for plan, _ in candidates
        }
        record["active_sectors"] = (
            {} if commitment is None else dict(
                zip(commitment.symbols, commitment.frozen_policy_sectors, strict=True)
            )
        )
    return record


def _holdings_policy_decision_from_record(
    stored: object,
    *,
    held_symbols: frozenset[str],
    candidates: tuple[tuple[PaperTradePlan, PortfolioPolicyEvidence], ...],
) -> HoldingsPolicyDecision:
    """Frozen decisions for assessed symbols; current holdings for any other symbol."""
    if not isinstance(stored, dict):
        raise ValueError("Frozen holdings-policy record is invalid.")
    frozen_held = stored.get("held_symbols")
    assessed = stored.get("assessed_symbols")
    blocked = stored.get("blocked")
    if (
        not isinstance(frozen_held, list)
        or not isinstance(assessed, list)
        or not isinstance(blocked, dict)
        or any(not isinstance(value, str) for value in (*frozen_held, *assessed))
        or any(
            not isinstance(symbol, str)
            or symbol not in assessed
            or not isinstance(reasons, list)
            or not reasons
            or any(not isinstance(reason, str) for reason in reasons)
            for symbol, reasons in blocked.items()
        )
    ):
        raise ValueError("Frozen holdings-policy record is invalid.")
    assessed_set = frozenset(assessed)
    symbols = frozenset(plan.symbol for plan, _ in candidates)
    held = frozenset(
        symbol
        for symbol in symbols
        if (symbol in frozen_held if symbol in assessed_set else symbol in held_symbols)
    )
    return HoldingsPolicyDecision(
        held_symbols=held,
        blocked={
            symbol: tuple(reasons)
            for symbol, reasons in blocked.items()
            if symbol in symbols and symbol not in held
        },
    )


def _require_full_nomination_list(
    session: Session, parameters: Mapping[str, object], *, nomination_limit: int
) -> None:
    """A wide release needs the session's discovery run at the wide limit.

    The run must hold ``min(eligible_before_limit, nomination_limit)``
    nominations ranked 1..n. A run recorded under the legacy limit (a cut that
    started before the deploy) would silently release a short universe and
    could not reproduce the origin tiers; it fails closed instead.
    """
    run = session.execute(text("""
        SELECT d.nomination_count, d.eligible_before_limit,
               count(n.id) AS persisted, min(n.liquidity_rank) AS first_rank,
               max(n.liquidity_rank) AS last_rank,
               count(DISTINCT n.liquidity_rank) AS distinct_ranks
        FROM universe_discovery_runs d
        LEFT JOIN universe_nominations n ON n.discovery_run_id = d.id
        WHERE d.signal_session = :signal_session
          AND d.discovery_version = :discovery_version AND d.complete = true
        GROUP BY d.id, d.nomination_count, d.eligible_before_limit
    """), dict(parameters)).mappings().all()
    if len(run) != 1:
        raise ValueError("Wide Paper universe requires exactly one complete discovery run.")
    row = run[0]
    expected = min(int(row["eligible_before_limit"]), nomination_limit)
    if (
        row["nomination_count"] != expected
        or row["persisted"] != expected
        or row["first_rank"] != 1
        or row["last_rank"] != expected
        or row["distinct_ranks"] != expected
    ):
        raise ValueError("Wide Paper universe requires the full wide nomination list.")


def _append_audit(
    session: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    idempotency_key: str,
    data: dict[str, object],
    occurred_at: datetime,
) -> None:
    session.execute(
        text(
            """
            INSERT INTO audit_events
              (id, actor, action, entity_type, entity_id, event_data, occurred_at,
               idempotency_key)
            VALUES (:id, 'system:champion-v1-worker', :action, :entity_type, :entity_id,
                    CAST(:event_data AS jsonb), :occurred_at, :idempotency_key)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": _id(f"audit:{idempotency_key}"),
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "event_data": _json(data),
            "occurred_at": occurred_at,
            "idempotency_key": idempotency_key,
        },
    )


def _verify_frozen_release(
    session: Session,
    release: StrategyRelease,
    *,
    activation_event_id: uuid.UUID,
) -> uuid.UUID:
    """W-47 Part B: the latest activation row is exactly this FROZEN identity (B-2 step 4).

    Called under the activation lock. Returns the stored strategy version id; never writes.
    """
    row = (
        session.execute(
            text(
                """
                WITH latest AS (
                  SELECT *
                  FROM paper_strategy_activation_events
                  ORDER BY occurred_at DESC, id DESC
                  LIMIT 1
                )
                SELECT latest.id AS activation_event_id, latest.action,
                       latest.paper_authority, latest.live_authority, strategy.id,
                       strategy.strategy_id, strategy.version,
                       strategy.parameter_hash, strategy.code_hash,
                       parameters.schema_version, parameters.family,
                       parameters.parameter_hash AS stored_parameter_hash,
                       parameters.parameters
                FROM latest
                JOIN strategy_versions strategy
                  ON strategy.id = latest.strategy_version_id
                JOIN strategy_parameter_sets parameters
                  ON parameters.strategy_version_id = strategy.id
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("Frozen Paper strategy identity is unavailable.")
    if (
        row["activation_event_id"] != activation_event_id
        or row["action"] != "FROZEN"
        or row["paper_authority"] is not False
        or row["live_authority"] is not False
        or row["strategy_id"] != release.strategy_id
        or row["version"] != release.version
        or row["parameter_hash"] != release.parameter_hash
        or row["stored_parameter_hash"] != release.parameter_hash
        or row["code_hash"] != release.code_hash
        or row["schema_version"] != PARAMETER_SCHEMA_VERSION
        or row["family"] != "trend_pullback_v1"
        or row["parameters"] != release.parameters.as_json_value()
    ):
        raise ValueError("The latest FROZEN activation does not bind this evaluation identity.")
    return uuid.UUID(str(row["id"]))


def _verify_promoted_release(
    session: Session,
    release: StrategyRelease,
    strategy_version_id: uuid.UUID,
) -> None:
    """Require the latest append-only Paper authority event to bind this release."""
    row = (
        session.execute(
            text(
                """
                WITH latest AS (
                  SELECT *
                  FROM paper_strategy_activation_events
                  ORDER BY occurred_at DESC, id DESC
                  LIMIT 1
                )
                SELECT latest.action, latest.paper_authority,
                       latest.live_authority, strategy.id,
                       strategy.strategy_id, strategy.version,
                       strategy.parameter_hash, strategy.code_hash,
                       parameters.schema_version, parameters.family,
                       parameters.parameter_hash AS stored_parameter_hash,
                       parameters.parameters
                FROM latest
                JOIN strategy_versions strategy
                  ON strategy.id = latest.strategy_version_id
                JOIN strategy_parameter_sets parameters
                  ON parameters.strategy_version_id = strategy.id
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("Promoted Paper strategy authority is unavailable.")
    expected = release.parameters.as_json_value()
    if (
        row["action"] not in {"PROMOTED", "EXPERIMENTAL", "ROLLED_BACK"}
        or not row["paper_authority"]
        or row["live_authority"]
        or row["id"] != strategy_version_id
        or row["strategy_id"] != release.strategy_id
        or row["version"] != release.version
        or row["parameter_hash"] != release.parameter_hash
        or row["stored_parameter_hash"] != release.parameter_hash
        or row["code_hash"] != release.code_hash
        or row["schema_version"] != PARAMETER_SCHEMA_VERSION
        or row["family"] != "trend_pullback_v1"
        or row["parameters"] != expected
    ):
        raise ValueError("Promoted Paper strategy authority does not match its release.")


def _planner_evaluation_state(
    session: Session, *, row: dict[str, Any], signal_session: date, release: StrategyRelease,
    published_at: datetime,
) -> tuple[bool, bool]:
    """Return (usable as published, has an input conflict recorded after publication)."""
    return _evaluation_state(
        session, row=row, signal_session=signal_session, release=release,
        published_at=published_at, statuses=frozenset({"ACCEPTED", "REJECTED", "CAPACITY_SKIPPED"}),
    )


def _evaluation_only_output_state(
    session: Session, *, row: dict[str, Any], signal_session: date, release: StrategyRelease,
    published_at: datetime,
) -> tuple[bool, bool]:
    """W-47 Part B sibling verifier: ENTRY_AUTHORITY_DISABLED and REJECTED under the
    FROZEN identity, for an evaluation-only cut's restart and the Shadow rebuild."""
    return _evaluation_state(
        session, row=row, signal_session=signal_session, release=release,
        published_at=published_at, statuses=frozenset(EVALUATION_ONLY_STATUSES),
    )


def _evaluation_state(
    session: Session, *, row: dict[str, Any], signal_session: date, release: StrategyRelease,
    published_at: datetime, statuses: frozenset[str],
) -> tuple[bool, bool]:
    from swing_trading_assistant.ingestion import BarIngestionError, normalize_massive_daily_bars
    from swing_trading_assistant.strategy.shadow_planning_replay import FrozenDailyBarsSource
    from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

    snapshot = row["decision_snapshot"]
    hashes = snapshot.get("bar_content_hashes") if isinstance(snapshot, dict) else None
    if (
        row["parameter_hash"] != release.parameter_hash or row["code_hash"] != release.code_hash
        or row["status"] not in statuses
        or not isinstance(snapshot, dict) or snapshot.get("schema_version") != "1.0"
        or snapshot.get("status") != row["status"]
        or snapshot.get("strategy_id") != release.strategy_id
        or snapshot.get("strategy_version") != release.version
        or snapshot.get("parameter_hash") != release.parameter_hash
        or snapshot.get("code_hash") != release.code_hash
        or snapshot.get("effective_regime") not in {item.value for item in Regime}
        or not isinstance(hashes, list) or len(hashes) != 252
        or any(not isinstance(value, str) or len(value) != 64
               or any(char not in "0123456789abcdef" for char in value) for value in hashes)
        or _hash_json(snapshot) != row["decision_hash"]
        or _hash_json({
            "bar_content_hashes": hashes, "effective_regime": snapshot.get("effective_regime"),
            "strategy_id": release.strategy_id, "strategy_version": release.version,
        }) != row["input_hash"]
    ):
        return False, False
    calendar = tuple(reversed(tuple(
        MarketSession(**dict(item)) for item in session.execute(text("""
            SELECT session_date, open_at, close_at, source, calendar_version
            FROM market_sessions WHERE session_date <= :signal
            ORDER BY session_date DESC LIMIT 252
        """), {"signal": signal_session}).mappings()
    )))
    if len(calendar) != 252 or calendar[-1].session_date != signal_session:
        return False, False
    evaluation_key = f"{release.strategy_id}:{release.version}:{row['symbol']}:{signal_session}"
    # One scan. A daily-bar conflict in the used history always blocks; an
    # evaluation conflict blocks unless it was recorded after publication.
    conflicts = session.execute(text("""
        SELECT
          COALESCE(bool_or(action='DAILY_BAR_CONFLICT_QUARANTINED'
                           OR occurred_at <= :published_at), false) AS blocking,
          COALESCE(bool_or(action='EVALUATION_INPUT_CONFLICT_QUARANTINED'
                           AND occurred_at > :published_at), false) AS later
        FROM audit_events
        WHERE (action='EVALUATION_INPUT_CONFLICT_QUARANTINED'
               AND event_data->>'evaluation_key'=:evaluation_key)
           OR (action='DAILY_BAR_CONFLICT_QUARANTINED' AND entity_id=:instrument_id
               AND event_data->>'symbol'=:symbol AND event_data->>'session'=ANY(:sessions))
    """), {
        "evaluation_key": evaluation_key, "instrument_id": row["instrument_id"],
        "symbol": row["symbol"], "sessions": [item.session_date.isoformat() for item in calendar],
        "published_at": published_at,
    }).mappings().one()
    if conflicts["blocking"]:
        return False, False
    try:
        response = FrozenDailyBarsSource(
            session=session, as_of=row["created_at"],
            expected_hashes={row["symbol"]: tuple(hashes)},
        ).daily_bars_response(row["symbol"], calendar[0].session_date, signal_session)
        normalized = normalize_massive_daily_bars(
            response, expected_sessions=calendar, ingested_at=row["created_at"],
        )
        if [item.raw_content_hash for item in normalized] != hashes:
            return False, False
    except (ShadowEvidenceError, BarIngestionError, KeyError, TypeError, ValueError, OverflowError):
        return False, False
    return True, bool(conflicts["later"])


def _evaluation_snapshot(
    evaluation: Evaluation,
    bars: tuple[NormalizedDailyBar, ...],
    regime: Regime,
    status: str,
    release: StrategyRelease = BASELINE_RELEASE,
) -> dict[str, object]:
    features = dict(evaluation.decision_snapshot)
    portfolio_selection = features.pop("portfolio_selection", None)
    candidate: dict[str, object] | None = None
    if evaluation.candidate is not None:
        candidate = _json_safe(asdict(evaluation.candidate))
    snapshot: dict[str, object] = {
        "schema_version": "1.0",
        "strategy_id": release.strategy_id,
        "strategy_version": release.version,
        "parameter_hash": release.parameter_hash,
        "code_hash": release.code_hash,
        "status": status,
        "effective_regime": regime.value,
        "research_gate": "NOT_REQUIRED_RESEARCH_DISABLED",
        "bar_content_hashes": [bar.raw_content_hash for bar in bars],
        "features": features,
        "candidate": candidate,
        "rejection_reasons": list(evaluation.rejection_reasons),
    }
    if portfolio_selection is not None:
        snapshot["portfolio_selection"] = portfolio_selection
    return snapshot


def _input_hash(
    bars: tuple[NormalizedDailyBar, ...],
    regime: Regime,
    release: StrategyRelease = BASELINE_RELEASE,
) -> str:
    return _hash_json(
        {
            "bar_content_hashes": [bar.raw_content_hash for bar in bars],
            "effective_regime": regime.value,
            "strategy_id": release.strategy_id,
            "strategy_version": release.version,
        }
    )


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _json(value: object) -> str:
    return json.dumps(_json_safe(value), sort_keys=True, separators=(",", ":"))


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _id(name: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, name)
