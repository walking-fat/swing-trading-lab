"""Append-only persistence for research with no executable/promotion tables."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.execution.paper import PaperExecutionGates
from swing_trading_assistant.persistence.paper_execution import _portfolio_policy_evidence_from_row
from swing_trading_assistant.portfolio_policy import (
    incremental_portfolio_policy_reasons,
    portfolio_capacity_reasons,
)
from swing_trading_assistant.strategy.cancellation_study import (
    CancellationStudyManifest,
    CancellationStudyPlan,
    apply_cancellation_study_observation,
    study_portfolio_seed,
    study_reference_plan,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowCycleCursor,
    ShadowIntervalSettlementFacts,
    ShadowLifecycle,
    ShadowPendingSettlement,
    ShadowPlanState,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    ShadowValuationRequest,
    capture_shadow_cycle_observation,
    shadow_canonical_json,
)
from swing_trading_assistant.strategy.shadow_repository import (
    _activation_from_snapshot,
    _lifecycle_from_value,
    _paper_plan_from_value,
    _policy_evidence_from_value,
)
from swing_trading_assistant.strategy.shadow_runtime import CONSOLIDATED_MINUTE_SETTLEMENT_DELAY


def _json(value: object) -> str:
    return shadow_canonical_json(value)


def _hash(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _manifest(value: dict[str, Any]) -> CancellationStudyManifest:
    return CancellationStudyManifest(
        id=UUID(value["id"]),
        frozen_at=datetime.fromisoformat(value["frozen_at"]),
        strategy_id=value["strategy_id"],
        strategy_version=value["strategy_version"],
        expected_sessions=tuple(date.fromisoformat(day) for day in value["expected_sessions"]),
        market_calendar_hash=value["market_calendar_hash"],
        planning_policy_hash=value["planning_policy_hash"],
        minimum_pairs=value.get("minimum_pairs"),
    )


def _plan(value: dict[str, Any]) -> CancellationStudyPlan:
    return CancellationStudyPlan(
        id=UUID(value["id"]),
        program=_manifest(value["program"]),
        cohort=ShadowCohort(value["cohort"]),
        signal_session=date.fromisoformat(value["signal_session"]),
        paper_plan=_paper_plan_from_value(value["paper_plan"]),
        source_evaluation_id=UUID(value["source_evaluation_id"]),
        source_evaluation_hash=value["source_evaluation_hash"],
        portfolio_policy_evidence=_policy_evidence_from_value(value["portfolio_policy_evidence"]),
        selection_rank=value["selection_rank"],
    )


def _facts(value: dict[str, Any]) -> ShadowRawCycleFacts:
    fields = dict(value)
    fields["activation"] = _activation_from_snapshot(fields["activation"])
    fields["gates"] = PaperExecutionGates(**fields["gates"])
    fields["market_session"] = date.fromisoformat(fields["market_session"])
    for key in (
        "regular_window_started_at",
        "regular_window_ended_at",
        "evidence_cutoff_at",
        "received_at",
        "event_snapshot_source_at",
        "interval_started_at",
        "interval_ended_at",
        "interval_min_ask_at",
    ):
        if fields.get(key) is not None:
            fields[key] = datetime.fromisoformat(fields[key])
    for key in ("interval_low_trade", "interval_min_ask"):
        if fields.get(key) is not None:
            fields[key] = Decimal(fields[key])
    for key in ("interval_page_hashes", "interval_event_hashes"):
        fields[key] = tuple(fields[key])
    return ShadowRawCycleFacts(**fields)


def _pending(row: Any) -> ShadowPendingSettlement:
    return ShadowPendingSettlement(
        id=row["id"],
        plan_id=row["plan_id"],
        sequence=row["sequence"],
        previous_raw_cycle_hash=row["previous_hash"],
        raw_cycle_hash=row["raw_hash"],
        facts=_facts(row["facts"]),
    )


class PostgresCancellationStudyRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    @staticmethod
    def _lock(session: Session, study_id: UUID) -> None:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"cancellation-study:{study_id}"},
        )

    def freeze_manifest(self, manifest: CancellationStudyManifest) -> bool:
        with self._factory.begin() as session:
            self._lock(session, manifest.id)
            existing = session.execute(
                text("SELECT manifest_hash FROM cancellation_study_manifests WHERE id=:id"),
                {"id": manifest.id},
            ).scalar_one_or_none()
            if existing is not None:
                if existing != manifest.program_hash:
                    raise ValueError("Study manifest identity cannot be changed.")
                return False
            sessions: tuple[date, ...] = tuple(
                session.execute(
                    text(
                        "SELECT session_date FROM market_sessions WHERE close_at > :enabled "
                        "ORDER BY session_date LIMIT 15"
                    ),
                    {"enabled": manifest.frozen_at},
                ).scalars()
            )
            if sessions != manifest.expected_sessions:
                raise ValueError("Study must freeze the next 15 expected exchange sessions.")
            session.execute(
                text(
                    "INSERT INTO cancellation_study_manifests "
                    "(id,manifest_hash,manifest,enabled_at) "
                    "VALUES (:id,:hash,CAST(:value AS jsonb),:at)"
                ),
                {
                    "id": manifest.id,
                    "hash": manifest.program_hash,
                    "value": _json(asdict(manifest)),
                    "at": manifest.frozen_at,
                },
            )
            return True

    def active_manifest(
        self, *, strategy_id: str, strategy_version: str
    ) -> CancellationStudyManifest | None:
        """Newest window bound to this strategy id AND version (W-45).

        A manifest of another strategy or version is a separate, closed study:
        it is never returned here, so it can neither block nor absorb a new one.
        """
        with self._factory() as session:
            value = session.execute(
                text(
                    "SELECT manifest FROM cancellation_study_manifests "
                    "WHERE manifest->>'strategy_id'=:strategy_id "
                    "AND manifest->>'strategy_version'=:strategy_version "
                    "ORDER BY enabled_at DESC,id DESC LIMIT 1"
                ),
                {"strategy_id": strategy_id, "strategy_version": strategy_version},
            ).scalar_one_or_none()
        return None if value is None else _manifest(value)

    def _pairs(
        self, session: Session, study_id: UUID, cohort: ShadowCohort
    ) -> tuple[tuple[CancellationStudyPlan, ShadowLifecycle], ...]:
        rows = session.execute(
            text(
                "SELECT plan.plan, event.lifecycle FROM cancellation_study_plans plan "
                "LEFT JOIN LATERAL (SELECT lifecycle FROM cancellation_study_events "
                "WHERE plan_id=plan.id ORDER BY sequence DESC LIMIT 1) event ON true "
                "WHERE study_id=:study AND cohort=:cohort "
                "ORDER BY signal_session,selection_rank,plan.id"
            ),
            {"study": study_id, "cohort": cohort.value},
        ).mappings()
        return tuple(
            (
                _plan(row["plan"]),
                ShadowLifecycle()
                if row["lifecycle"] is None
                else _lifecycle_from_value(row["lifecycle"]),
            )
            for row in rows
        )

    def enroll_pair(
        self,
        *,
        baseline: CancellationStudyPlan,
        challenger: CancellationStudyPlan,
        production_plan_id: UUID,
        instrument_id: UUID,
        enrolled_at: datetime,
    ) -> bool:
        if (
            baseline.cohort is not ShadowCohort.BASE
            or challenger.cohort is not ShadowCohort.CHALLENGER
            or baseline.program != challenger.program
            or baseline.paper_plan != challenger.paper_plan
            or baseline.source_evaluation_id != challenger.source_evaluation_id
            or baseline.source_evaluation_hash != challenger.source_evaluation_hash
            or baseline.portfolio_policy_evidence != challenger.portfolio_policy_evidence
            or baseline.signal_session != challenger.signal_session
            or baseline.selection_rank != challenger.selection_rank
            or enrolled_at < baseline.program.frozen_at
            or enrolled_at >= baseline.paper_plan.valid_from
        ):
            raise ValueError("Study pair must be identical except cancellation branch.")
        with self._factory.begin() as session:
            self._lock(session, baseline.program.id)
            persisted_hash: str = session.execute(
                text("SELECT manifest_hash FROM cancellation_study_manifests WHERE id=:id"),
                {"id": baseline.program.id},
            ).scalar_one()
            if persisted_hash != baseline.program.program_hash:
                raise ValueError("Enrollment must bind the persisted frozen study manifest.")
            existing = session.execute(
                text(
                    "SELECT id,plan_hash FROM cancellation_study_plans "
                    "WHERE study_id=:study AND production_plan_id=:production"
                ),
                {"study": baseline.program.id, "production": production_plan_id},
            ).all()
            if existing:
                expected = {(p.id, _hash(asdict(p))) for p in (baseline, challenger)}
                if set(existing) != expected:
                    raise ValueError("Conflicting paired enrollment.")
                return False
            source = (
                session.execute(
                    text(
                        "SELECT plan.state,plan.published_at,evaluation.status,"
                        "EXISTS(SELECT 1 FROM order_intents intent "
                        "WHERE intent.trade_plan_id=plan.id) AS has_order_intent,"
                        "plan.decision_snapshot AS source_plan,"
                        "signal.setup_key AS signal_setup_key,"
                        "signal.decision_hash AS signal_decision_hash,"
                        "signal.decision_snapshot AS signal_decision_snapshot,"
                        "evaluation.status AS evaluation_status,"
                        "evaluation.decision_hash AS evaluation_decision_hash,"
                        "evaluation.decision_snapshot AS evaluation_decision_snapshot,"
                        "evaluation.decision_hash, "
                        "evaluation.instrument_id,evaluation.signal_session FROM trade_plans plan "
                        "JOIN signals signal ON signal.id=plan.signal_id "
                        "JOIN strategy_evaluations evaluation ON evaluation.id=:evaluation "
                        "AND evaluation.instrument_id=signal.instrument_id "
                        "AND evaluation.strategy_version_id=signal.strategy_version_id "
                        "AND evaluation.signal_session=signal.signal_session "
                        "AND evaluation.decision_hash=signal.decision_hash "
                        "WHERE plan.id=:production FOR SHARE OF plan"
                    ),
                    {"evaluation": baseline.source_evaluation_id, "production": production_plan_id},
                )
                .mappings()
                .one()
            )
            if (
                source["state"] != "PUBLISHED_NO_SUBMISSION"
                or source["has_order_intent"]
                or source["status"] != "ACCEPTED"
                or source["published_at"] < baseline.program.frozen_at
                or source["published_at"] > enrolled_at
                or source["decision_hash"] != baseline.source_evaluation_hash
                or source["instrument_id"] != instrument_id
                or source["signal_session"] != baseline.signal_session
            ):
                raise ValueError("Enrollment requires prospective accepted unsubmitted source.")
            original = _paper_plan_from_value(source["source_plan"])
            if study_reference_plan(original) != baseline.paper_plan:
                raise ValueError("Study sizing must reproduce its fixed-cash production reference.")
            policy = _portfolio_policy_evidence_from_row(session, row=source, plan=original)
            if policy != baseline.portfolio_policy_evidence:
                raise ValueError(
                    "Study policy evidence must reproduce its immutable signal source."
                )
            if (
                source["signal_decision_snapshot"]["portfolio_selection"]["selection_rank"]
                != baseline.selection_rank
            ):
                raise ValueError("Study rank must reproduce its immutable signal source.")
            for field in (
                "strategy_id",
                "strategy_version",
                "symbol",
                "side",
                "entry_order_type",
                "entry_trigger",
                "maximum_entry",
                "initial_stop",
                "pullback_low",
                "valid_from",
                "expires_at",
                "exit_lifecycle",
                "setup_key",
                "portfolio_policy_version",
                "effective_regime",
            ):
                if getattr(original, field) != getattr(baseline.paper_plan, field):
                    raise ValueError("Research plan changed a non-sizing production condition.")
            for plan in (baseline, challenger):
                session.execute(
                    text(
                        "INSERT INTO cancellation_study_plans "
                        "(id,study_id,production_plan_id,instrument_id,cohort,signal_session,"
                        "selection_rank,plan_hash,plan,enrolled_at) VALUES "
                        "(:id,:study,:production,:instrument,:cohort,:day,:rank,:hash,"
                        "CAST(:value AS jsonb),:at)"
                    ),
                    {
                        "id": plan.id,
                        "study": plan.program.id,
                        "production": production_plan_id,
                        "instrument": instrument_id,
                        "cohort": plan.cohort.value,
                        "day": plan.signal_session,
                        "rank": plan.selection_rank,
                        "hash": _hash(asdict(plan)),
                        "value": _json(asdict(plan)),
                        "at": enrolled_at,
                    },
                )
            return True

    def _load(
        self, session: Session, plan_id: UUID
    ) -> tuple[CancellationStudyPlan, ShadowLifecycle]:
        value: dict[str, Any] = session.execute(
            text("SELECT plan FROM cancellation_study_plans WHERE id=:id"), {"id": plan_id}
        ).scalar_one()
        plan = _plan(value)
        self._lock(session, plan.program.id)
        lifecycle: dict[str, Any] | None = session.execute(
            text(
                "SELECT lifecycle FROM cancellation_study_events "
                "WHERE plan_id=:id ORDER BY sequence DESC LIMIT 1"
            ),
            {"id": plan_id},
        ).scalar_one_or_none()
        return plan, (
            ShadowLifecycle() if lifecycle is None else _lifecycle_from_value(lifecycle)
        )

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]:
        with self._factory() as session:
            ids: tuple[UUID, ...] = tuple(
                session.execute(text("SELECT id FROM cancellation_study_manifests")).scalars()
            )
            pairs = tuple(
                pair
                for identity in ids
                for cohort in ShadowCohort
                for pair in self._pairs(session, identity, cohort)
            )
        return tuple(
            ShadowCycleCursor(plan=plan, lifecycle=life)
            for plan, life in pairs
            if life.state
            in {
                ShadowPlanState.WAITING,
                ShadowPlanState.ENTRY_PENDING,
                ShadowPlanState.OPEN,
                ShadowPlanState.REDUCED,
            }
            and plan.paper_plan.valid_from <= now
            or (
                life.state is ShadowPlanState.INCOMPLETE
                and life.entry_at is None
                and plan.paper_plan.valid_from <= now <= plan.paper_plan.expires_at
            )
        )

    def observation_due_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]:
        """Exclude proved market/sampling no-ops, never an uncertain provider read.

        Calendar rows are the already persisted authoritative exchange schedule.
        Missing calendar bounds stay due (unknown), rather than proving a closure.
        Outstanding raw evidence remains pending until its exact minute is available.
        """
        cursors = self.pending_plan_cursors(now=now)
        with self._factory() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT session_date,open_at,close_at FROM market_sessions "
                        "WHERE source='alpaca' "
                        "AND calendar_version='alpaca-v2' AND ingested_at<=:now ORDER BY open_at"
                    ),
                    {"now": now},
                )
                .mappings()
                .all()
            )
            today = now.astimezone(ZoneInfo("America/New_York")).date()
            receipt = session.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action='MARKET_CALENDAR_RANGE_CAPTURED' "
                    "AND occurred_at<=:now AND event_data->>'requested_start'<=:day "
                    "AND event_data->>'requested_end'>=:day "
                    "ORDER BY occurred_at DESC,id DESC LIMIT 1"
                ),
                {"now": now, "day": today.isoformat()},
            ).scalar_one_or_none()
        current = next(
            (
                row
                for row in rows
                if row["open_at"] <= now <= row["close_at"] + timedelta(minutes=30)
            ),
            None,
        )
        known_day = next((row for row in rows if row["session_date"] == today), None)
        bounded_closed = current is None and known_day is not None
        if current is None and known_day is None and isinstance(receipt, dict):
            try:
                captured = receipt["sessions"]
                by_date = {row["session_date"].isoformat(): row for row in rows}
                bounded_closed = (
                    receipt["complete"] is True
                    and receipt["source"] == "alpaca"
                    and receipt["calendar_version"] == "alpaca-v2"
                    and bool(captured)
                    and len({item["session_date"] for item in captured}) == len(captured)
                    and all(
                        item["session_date"] in by_date
                        and datetime.fromisoformat(item["open_at"])
                        == by_date[item["session_date"]]["open_at"]
                        and datetime.fromisoformat(item["close_at"])
                        == by_date[item["session_date"]]["close_at"]
                        for item in captured
                    )
                    and today.isoformat() not in {item["session_date"] for item in captured}
                )
            except (KeyError, TypeError, ValueError):
                bounded_closed = False
        pending = {raw.plan_id: raw for raw in self.pending_settlements(now=now)}
        result = []
        for cursor in cursors:
            raw = pending.get(cursor.plan.id)
            if raw is not None:
                # Retry settlement only after its availability delay, independent
                # of whether the market has since closed. Missing minutes remain
                # pending, not a gap in an already captured source observation.
                if now >= raw.facts.evidence_cutoff_at + CONSOLIDATED_MINUTE_SETTLEMENT_DELAY:
                    result.append(cursor)
                continue
            if bounded_closed:
                continue
            if current is not None:
                is_position = cursor.lifecycle.state in {
                    ShadowPlanState.OPEN,
                    ShadowPlanState.REDUCED,
                }
                if now == current["close_at"]:
                    continue
                if (
                    cursor.lifecycle.state in {ShadowPlanState.WAITING, ShadowPlanState.INCOMPLETE}
                    and now >= current["close_at"]
                ):
                    continue
                if is_position:
                    cutoff = min(now.replace(second=0, microsecond=0), current["close_at"])
                    previous = cursor.lifecycle.last_evidence_cutoff_at
                    if cutoff <= current["open_at"] or (
                        previous is not None and cutoff <= previous
                    ):
                        continue
            result.append(cursor)
        return tuple(result)

    def _capture(
        self,
        session: Session,
        plan: CancellationStudyPlan,
        life: ShadowLifecycle,
        facts: ShadowRawCycleFacts,
    ) -> Any:
        if (
            facts.received_at < facts.evidence_cutoff_at
            or facts.evidence_cutoff_at < plan.program.frozen_at
            or not facts.regular_window_started_at
            <= facts.evidence_cutoff_at
            <= facts.regular_window_ended_at
            or (facts.interval_complete and life.state is not ShadowPlanState.ENTRY_PENDING)
        ):
            raise ValueError("Invalid realtime evidence window.")
        existing = (
            session.execute(
                text(
                    "SELECT * FROM cancellation_study_raw_cycles "
                    "WHERE plan_id=:id AND cutoff_at=:at"
                ),
                {"id": plan.id, "at": facts.evidence_cutoff_at},
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            if existing["facts"] != json.loads(_json(asdict(facts))):
                raise ValueError("Conflicting raw capture at the same cutoff.")
            return existing
        previous = (
            session.execute(
                text(
                    "SELECT * FROM cancellation_study_raw_cycles "
                    "WHERE plan_id=:id ORDER BY sequence DESC LIMIT 1"
                ),
                {"id": plan.id},
            )
            .mappings()
            .one_or_none()
        )
        if previous is not None and previous["cutoff_at"] >= facts.evidence_cutoff_at:
            raise ValueError("Research observations must be captured in timestamp order.")
        pending = session.execute(
            text(
                "SELECT raw.id FROM cancellation_study_raw_cycles raw "
                "LEFT JOIN cancellation_study_events event ON event.raw_id=raw.id "
                "WHERE raw.plan_id=:id AND event.id IS NULL LIMIT 1"
            ),
            {"id": plan.id},
        ).scalar_one_or_none()
        if pending is not None:
            raise ValueError("Earlier study capture remains unsettled.")
        sequence = 1 if previous is None else previous["sequence"] + 1
        previous_hash = None if previous is None else previous["raw_hash"]
        digest = _hash(
            {
                "plan": plan.id,
                "sequence": sequence,
                "previous": previous_hash,
                "facts": asdict(facts),
            }
        )
        return (
            session.execute(
                text(
                    "INSERT INTO cancellation_study_raw_cycles "
                    "(id,plan_id,sequence,cutoff_at,previous_hash,raw_hash,facts) VALUES "
                    "(:id,:plan,:sequence,:at,:previous,:hash,CAST(:facts AS jsonb)) RETURNING *"
                ),
                {
                    "id": uuid5(NAMESPACE_URL, digest),
                    "plan": plan.id,
                    "sequence": sequence,
                    "at": facts.evidence_cutoff_at,
                    "previous": previous_hash,
                    "hash": digest,
                    "facts": _json(asdict(facts)),
                },
            )
            .mappings()
            .one()
        )

    def capture_realtime_cycle(
        self, *, plan_id: UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement:
        with self._factory.begin() as session:
            plan, life = self._load(session, plan_id)
            if life.state not in {ShadowPlanState.OPEN, ShadowPlanState.REDUCED}:
                raise ValueError("Two-phase settlement requires an open hypothetical position.")
            return _pending(self._capture(session, plan, life, facts))

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]:
        with self._factory() as session:
            rows = session.execute(
                text(
                    "SELECT raw.* FROM cancellation_study_raw_cycles raw "
                    "LEFT JOIN cancellation_study_events event ON event.raw_id=raw.id "
                    "WHERE event.id IS NULL AND raw.cutoff_at < :now ORDER BY cutoff_at,plan_id"
                ),
                {"now": now},
            ).mappings()
            return tuple(_pending(row) for row in rows)

    def append_cycle_facts(self, *, plan_id: UUID, facts: ShadowRawCycleFacts) -> ShadowLifecycle:
        with self._factory.begin() as session:
            plan, life = self._load(session, plan_id)
            if life.state in {ShadowPlanState.OPEN, ShadowPlanState.REDUCED}:
                raise ValueError("Open research positions require frozen two-phase settlement.")
            raw = self._capture(session, plan, life, facts)
            return self._apply(session, plan, life, facts, raw)

    def finalize_cycle(
        self, *, raw_cycle_id: UUID, settlement: ShadowIntervalSettlementFacts
    ) -> ShadowLifecycle:
        with self._factory.begin() as session:
            raw = (
                session.execute(
                    text("SELECT * FROM cancellation_study_raw_cycles WHERE id=:id"),
                    {"id": raw_cycle_id},
                )
                .mappings()
                .one()
            )
            plan, life = self._load(session, raw["plan_id"])
            frozen = _facts(raw["facts"])
            if (
                settlement.interval_ended_at != frozen.evidence_cutoff_at
                or settlement.settled_at < frozen.received_at
            ):
                raise ValueError("Settlement cannot change cutoff or precede capture.")
            values = asdict(settlement)
            values.pop("settled_at")
            facts = replace(
                frozen, **values, received_at=settlement.settled_at, interval_complete=True
            )
            return self._apply(session, plan, life, facts, raw)

    def _apply(
        self,
        session: Session,
        plan: CancellationStudyPlan,
        life: ShadowLifecycle,
        facts: ShadowRawCycleFacts,
        raw: Any,
    ) -> ShadowLifecycle:
        saved = (
            session.execute(
                text(
                    "SELECT lifecycle,settlement_context FROM cancellation_study_events "
                    "WHERE raw_id=:id"
                ),
                {"id": raw["id"]},
            )
            .mappings()
            .one_or_none()
        )
        if saved is not None:
            if saved["settlement_context"].get("settled_facts") != json.loads(_json(asdict(facts))):
                raise ValueError("Conflicting settlement for immutable research observation.")
            return _lifecycle_from_value(saved["lifecycle"])
        values = asdict(facts)
        for field in ("activation", "gates"):
            values[field] = getattr(facts, field)
        values.pop("event_snapshot_current")
        values.pop("mandatory_event_exit_due")
        observation = capture_shadow_cycle_observation(
            plan=plan,
            sequence=life.last_sequence + 1,
            previous_observation_hash=life.last_observation_hash,
            lifecycle_state=life.state,
            **values,
        )
        if observation is None:
            raise ValueError("Research capture is outside its eligible lifecycle window.")
        holding = 0
        highest = None
        if life.entry_at is not None:
            holding = session.execute(
                text(
                    "SELECT count(*) FROM market_sessions "
                    "WHERE session_date BETWEEN :start AND :end"
                ),
                {"start": life.entry_at.date(), "end": facts.market_session},
            ).scalar_one()
            highest = (
                session.execute(
                    text(
                        "WITH lineage AS (SELECT session_date,close,ingested_at,raw_content_hash "
                        "FROM daily_bars WHERE instrument_id=(SELECT instrument_id FROM "
                        "cancellation_study_plans WHERE id=:plan) AND provider='massive' "
                        "AND quality_status='VALID' AND is_complete=true UNION ALL "
                        "SELECT session_date,close,observed_at,raw_content_hash "
                        "FROM daily_bar_revisions "
                        "WHERE instrument_id=(SELECT instrument_id FROM cancellation_study_plans "
                        "WHERE id=:plan) AND provider='massive'), canonical AS ("
                        "SELECT DISTINCT ON (session_date) * FROM lineage "
                        "WHERE ingested_at<=:cutoff ORDER BY session_date,ingested_at DESC) "
                        "SELECT canonical.*,market.close_at "
                        "FROM canonical JOIN market_sessions market USING(session_date) "
                        "WHERE session_date BETWEEN :start AND :end AND market.close_at<=:cutoff "
                        "ORDER BY canonical.close DESC,market.close_at DESC LIMIT 1"
                    ),
                    {
                        "plan": plan.id,
                        "cutoff": facts.evidence_cutoff_at,
                        "start": life.entry_at.date(),
                        "end": facts.market_session,
                    },
                )
                .mappings()
                .one_or_none()
            )
        result = apply_cancellation_study_observation(
            plan=plan,
            lifecycle=life,
            observation=observation,
            holding_session=holding,
            highest_complete_close=None if highest is None else highest["close"],
            highest_complete_close_at=None if highest is None else highest["close_at"],
            event_snapshot_current=facts.event_snapshot_current,
            mandatory_event_exit_due=facts.mandatory_event_exit_due,
        )
        gaps = session.execute(
            text(
                "SELECT reason FROM cancellation_study_gaps "
                "WHERE plan_id=:plan AND observed_at<=:cutoff LIMIT 1"
            ),
            {"plan": plan.id, "cutoff": facts.evidence_cutoff_at},
        ).scalar_one_or_none()
        if gaps is not None or life.state is ShadowPlanState.INCOMPLETE:
            result = replace(
                life,
                state=ShadowPlanState.INCOMPLETE,
                last_sequence=observation.sequence,
                last_observation_hash=observation.observation_hash,
                last_received_at=observation.received_at,
                last_evidence_cutoff_at=observation.evidence_cutoff_at,
                last_provider_trade_at=observation.activation.last_trade_at,
                source_observation_hashes=(
                    *life.source_observation_hashes,
                    observation.observation_hash,
                ),
                reason_codes=(
                    life.reason_codes
                    if gaps is None
                    else ("STUDY_OBSERVATION_COVERAGE_GAP", str(gaps))
                ),
            )
        if life.state is ShadowPlanState.WAITING and result.state is ShadowPlanState.ENTRY_PENDING:
            pairs = self._pairs(session, plan.program.id, plan.cohort)
            committed = tuple(
                (other, state)
                for other, state in pairs
                if state.entry_decided_at is not None or state.entry_at is not None
            )
            seed = study_portfolio_seed(committed)
            reasons = portfolio_capacity_reasons(
                active_plan_count=seed.active_plan_count,
                committed_risk=seed.committed_risk,
                committed_notional=seed.committed_notional,
                candidate_risk=plan.paper_plan.planned_risk,
                candidate_notional=plan.paper_plan.maximum_notional,
                equity=seed.equity,
                cash=seed.available_cash,
                buying_power=seed.available_buying_power,
            ) + incremental_portfolio_policy_reasons(
                seed.policy_evidence, plan.portfolio_policy_evidence
            )
            if any(
                state.state is ShadowPlanState.INCOMPLETE and state.entry_at is None
                for other, state in pairs
                if other.id != plan.id
            ):
                # An unobserved path may have consumed a slot/cash. Do not treat
                # absent hypothetical fills as proof that the branch is liquid.
                reasons = (*reasons, "STUDY_BRANCH_CAPACITY_UNCERTAIN")
            earlier = [
                state
                for other, state in pairs
                if (other.signal_session, other.selection_rank, str(other.id))
                < (plan.signal_session, plan.selection_rank, str(plan.id))
                and state.state is ShadowPlanState.WAITING
                and other.paper_plan.valid_from
                <= facts.evidence_cutoff_at
                <= other.paper_plan.expires_at
            ]
            if reasons:
                result = replace(
                    result,
                    state=ShadowPlanState.WAITING,
                    entry_decided_at=None,
                    reason_codes=reasons,
                )
            elif any(
                state.last_evidence_cutoff_at != facts.evidence_cutoff_at for state in earlier
            ):
                result = replace(
                    result,
                    state=ShadowPlanState.INCOMPLETE,
                    entry_decided_at=None,
                    reason_codes=("STUDY_ENTRY_ORDER_INCOMPLETE",),
                )
            else:
                claimed = session.execute(
                    text(
                        "INSERT INTO cancellation_study_entry_claims "
                        "(study_id,cohort,cutoff_at,plan_id,ledger) VALUES "
                        "(:study,:cohort,:at,:plan,CAST(:ledger AS jsonb)) "
                        "ON CONFLICT DO NOTHING RETURNING plan_id"
                    ),
                    {
                        "study": plan.program.id,
                        "cohort": plan.cohort.value,
                        "at": facts.evidence_cutoff_at,
                        "plan": plan.id,
                        "ledger": _json(asdict(seed)),
                    },
                ).scalar_one_or_none()
                if claimed is None:
                    result = replace(
                        result,
                        state=ShadowPlanState.WAITING,
                        entry_decided_at=None,
                        reason_codes=("STUDY_CYCLE_ENTRY_ALREADY_CLAIMED",),
                    )
        # The immutable raw/event chains retain every observation. Keep only the
        # current pointer here, avoiding a quadratic copied prefix per 30s cycle.
        result = replace(result, source_observation_hashes=(observation.observation_hash,))
        self._event(
            session,
            plan.id,
            result,
            facts.received_at,
            raw["id"],
            asdict(observation),
            {
                "holding_session": holding,
                "settled_facts": asdict(facts),
                "highest_close_source": None if highest is None else dict(highest),
            },
        )
        return result

    @staticmethod
    def _event(
        session: Session,
        plan_id: UUID,
        lifecycle: ShadowLifecycle,
        at: datetime,
        raw_id: UUID | None,
        observation: object,
        context: object,
    ) -> None:
        prior = (
            session.execute(
                text(
                    "SELECT sequence,event_hash FROM cancellation_study_events "
                    "WHERE plan_id=:id ORDER BY sequence DESC LIMIT 1"
                ),
                {"id": plan_id},
            )
            .mappings()
            .one_or_none()
        )
        sequence = 1 if prior is None else prior["sequence"] + 1
        previous = None if prior is None else prior["event_hash"]
        digest = _hash(
            {
                "plan": plan_id,
                "sequence": sequence,
                "previous": previous,
                "lifecycle": asdict(lifecycle),
                "raw": raw_id,
                "observation": observation,
                "context": context,
                "at": at,
            }
        )
        session.execute(
            text(
                "INSERT INTO cancellation_study_events "
                "(id,plan_id,raw_id,sequence,event_hash,previous_hash,observation,settlement_context,"
                "lifecycle,created_at) VALUES (:id,:plan,:raw,:sequence,:hash,:previous,"
                "CAST(:observation AS jsonb),CAST(:context AS jsonb),CAST(:life AS jsonb),:at)"
            ),
            {
                "id": uuid5(NAMESPACE_URL, digest),
                "plan": plan_id,
                "raw": raw_id,
                "sequence": sequence,
                "hash": digest,
                "previous": previous,
                "observation": _json(observation),
                "context": _json(context),
                "life": _json(asdict(lifecycle)),
                "at": at,
            },
        )

    def expire_waiting_plans(self, *, now: datetime) -> int:
        count = 0
        for cursor in self.pending_plan_cursors(now=now):
            if cursor.plan.paper_plan.expires_at >= now:
                continue
            with self._factory.begin() as session:
                plan, life = self._load(session, cursor.plan.id)
                if life.state in {ShadowPlanState.WAITING, ShadowPlanState.ENTRY_PENDING}:
                    result = replace(
                        life,
                        state=ShadowPlanState.INCOMPLETE,
                        reason_codes=("STUDY_ENTRY_WINDOW_ENDED_WITH_UNRESOLVED_EVIDENCE",),
                    )
                    self._event(session, plan.id, result, now, None, None, {})
                    count += 1
        return count

    def pending_valuation_requests(self, *, now: datetime) -> tuple[ShadowValuationRequest, ...]:
        # Only request actual historical session closes; no daily-OHLC fill inference.
        with self._factory() as session:
            rows = session.execute(
                text(
                    "SELECT DISTINCT plan.study_id,plan.instrument_id,"
                    "plan.plan->'paper_plan'->>'symbol' "
                    "AS symbol,market.close_at FROM cancellation_study_plans plan "
                    "JOIN LATERAL (SELECT lifecycle FROM cancellation_study_events "
                    "WHERE plan_id=plan.id ORDER BY sequence DESC LIMIT 1) event ON true "
                    "JOIN market_sessions market ON market.close_at <= :now "
                    "AND market.close_at >= CAST(event.lifecycle->>'entry_at' AS timestamptz) "
                    "AND market.close_at <= COALESCE("
                    "CAST(event.lifecycle->>'exit_at' AS timestamptz),:now) "
                    "LEFT JOIN cancellation_study_marks mark ON mark.study_id=plan.study_id "
                    "AND mark.instrument_id=plan.instrument_id AND mark.point_at=market.close_at "
                    "WHERE mark.study_id IS NULL ORDER BY market.close_at LIMIT 24"
                ),
                {"now": now},
            ).mappings()
            return tuple(
                ShadowValuationRequest(
                    row["study_id"], row["instrument_id"], row["symbol"], row["close_at"]
                )
                for row in rows
            )

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool:
        with self._factory.begin() as session:
            identity = session.execute(
                text(
                    "SELECT 1 FROM cancellation_study_plans "
                    "WHERE study_id=:study AND instrument_id=:instrument "
                    "AND plan->'paper_plan'->>'symbol'=:symbol LIMIT 1"
                ),
                {"study": mark.program_id, "instrument": mark.instrument_id, "symbol": mark.symbol},
            ).scalar_one_or_none()
            if identity is None:
                raise ValueError("Research valuation identity is not enrolled.")
            existing = session.execute(
                text(
                    "SELECT mark_hash FROM cancellation_study_marks "
                    "WHERE study_id=:study AND instrument_id=:instrument AND point_at=:at"
                ),
                {"study": mark.program_id, "instrument": mark.instrument_id, "at": mark.point_at},
            ).scalar_one_or_none()
            if existing is not None:
                if existing != mark.mark_hash:
                    raise ValueError("Conflicting immutable research valuation.")
                return False
            return (
                session.execute(
                    text(
                        "INSERT INTO cancellation_study_marks "
                        "(study_id,instrument_id,point_at,mark_hash,mark) VALUES "
                        "(:study,:instrument,:at,:hash,CAST(:value AS jsonb)) "
                        "ON CONFLICT DO NOTHING RETURNING study_id"
                    ),
                    {
                        "study": mark.program_id,
                        "instrument": mark.instrument_id,
                        "at": mark.point_at,
                        "hash": mark.mark_hash,
                        "value": _json(asdict(mark)),
                    },
                ).scalar_one_or_none()
                is not None
            )

    def record_gap(self, *, plan_ids: tuple[UUID, ...], now: datetime, reason: str) -> None:
        if not reason or len(reason) > 100:
            raise ValueError("Research gap reason must be a bounded diagnostic code.")
        with self._factory.begin() as session:
            for plan_id in plan_ids:
                session.execute(
                    text(
                        "INSERT INTO cancellation_study_gaps "
                        "(plan_id,observed_at,reason) VALUES (:id,:at,:reason) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {"id": plan_id, "at": now, "reason": reason},
                )

    def record_runtime_failure(
        self,
        *,
        stage: str,
        now: datetime,
        signal_session: date | None,
        reason: str,
        once_key: str | None = None,
    ) -> None:
        """Append one diagnostic row; with ``once_key`` at most one row per key.

        ``once_key`` gives a deterministic identity (insert-or-ignore), so a
        per-session notice repeated by every planner cycle is stored once.
        """
        if not stage or len(stage) > 64 or not reason or len(reason) > 100:
            raise ValueError("Study failure identity must use bounded diagnostic codes.")
        identity = uuid5(
            NAMESPACE_URL,
            _hash((stage, now, signal_session, reason))
            if once_key is None
            else f"cancellation-study-once:{once_key}",
        )
        with self._factory.begin() as session:
            session.execute(
                text(
                    "INSERT INTO cancellation_study_runtime_failures "
                    "(id,stage,observed_at,signal_session,reason) "
                    "VALUES (:id,:stage,:at,:day,:reason) "
                    "ON CONFLICT DO NOTHING"
                ),
                {
                    "id": identity,
                    "stage": stage,
                    "at": now,
                    "day": signal_session,
                    "reason": reason,
                },
            )

    def select_cycle(
        self,
        *,
        now: datetime,
        reserved_plan_ids: tuple[UUID, ...],
        reserved_symbols: tuple[str, ...],
        max_plans: int = 48,
        max_symbols: int = 24,
    ) -> tuple[ShadowCycleCursor, ...]:
        cursors = self.observation_due_cursors(now=now)
        budget_hash = _hash(
            {
                "reserved_plan_ids": sorted(map(str, reserved_plan_ids)),
                "reserved_symbols": sorted(reserved_symbols),
                "max_plans": max_plans,
                "max_symbols": max_symbols,
            }
        )
        with self._factory.begin() as session:
            self._lock(session, UUID(int=1))
            saved = (
                session.execute(
                    text(
                        "SELECT selected,budget_hash FROM cancellation_study_schedule "
                        "WHERE scheduled_at=:at"
                    ),
                    {"at": now},
                )
                .mappings()
                .one_or_none()
            )
            if saved is not None:
                if saved["budget_hash"] != budget_hash:
                    raise ValueError("Study scheduling budget changed for an immutable cycle.")
                identities = {UUID(item) for item in saved["selected"]}
                return tuple(cursor for cursor in cursors if cursor.plan.id in identities)
            prior = session.execute(
                text(
                    "SELECT last_plan_id FROM cancellation_study_schedule "
                    "ORDER BY scheduled_at DESC LIMIT 1"
                )
            ).scalar_one_or_none()
            groups: dict[tuple[str, str], list[ShadowCycleCursor]] = {}
            for cursor in cursors:
                key = (cursor.plan.program.program_hash, cursor.plan.paper_plan.decision_hash)
                groups.setdefault(key, []).append(cursor)
            ordered = sorted(groups.values(), key=lambda group: min(str(c.plan.id) for c in group))
            for index, group in enumerate(ordered):
                if any(cursor.plan.id == prior for cursor in group):
                    ordered = ordered[index + 1 :] + ordered[: index + 1]
                    break
            selected: list[ShadowCycleCursor] = []
            symbols = set(reserved_symbols)
            for group in ordered:
                symbol = group[0].plan.paper_plan.symbol
                if (
                    len(selected) + len(group) + len(reserved_plan_ids) <= max_plans
                    and len(symbols | {symbol}) <= max_symbols
                ):
                    selected.extend(group)
                    symbols.add(symbol)
            selected_ids = {cursor.plan.id for cursor in selected}
            pending_ids = {raw.plan_id for raw in self.pending_settlements(now=now)}
            for cursor in cursors:
                if cursor.plan.id not in selected_ids and cursor.plan.id not in pending_ids:
                    session.execute(
                        text(
                            "INSERT INTO cancellation_study_gaps "
                            "(plan_id,observed_at,reason) VALUES (:id,:at,'CAPTURE_CAPACITY') "
                            "ON CONFLICT DO NOTHING"
                        ),
                        {"id": cursor.plan.id, "at": now},
                    )
            session.execute(
                text(
                    "INSERT INTO cancellation_study_schedule "
                    "(id,scheduled_at,selected,last_plan_id,budget_hash) VALUES "
                    "(:id,:at,CAST(:selected AS jsonb),:last,:budget)"
                ),
                {
                    "id": uuid5(NAMESPACE_URL, f"cancellation-schedule:{now.isoformat()}"),
                    "at": now,
                    "selected": _json([str(cursor.plan.id) for cursor in selected]),
                    "last": selected[-1].plan.id if selected else prior,
                    "budget": budget_hash,
                },
            )
            return tuple(selected)
