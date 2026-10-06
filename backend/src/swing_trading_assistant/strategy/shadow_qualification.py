"""Rebuild Shadow evidence identities before granting any Paper promotion.

These checks validate persisted inputs, not a stored verdict's claim of validity.
Database hydration must use the governor's locked transaction; none of these
helpers opens a second session or grants execution authority.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, fields, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.execution.paper import ActivationObservation, PaperExecutionGates
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.strategy.shadow_challenger import (
    LEGACY_CALENDAR_LOOKAHEAD_SESSIONS,
    LEGACY_HOLDOUT_SESSIONS,
    LEGACY_MINIMUM_CALENDAR_SESSIONS,
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleObservation,
    ShadowEvaluation,
    ShadowLifecycle,
    ShadowNomination,
    ShadowPlan,
    ShadowPlanningRun,
    ShadowPlanState,
    ShadowRawCycleFacts,
    apply_shadow_observation,
    assess_shadow_promotion,
    nominate_shadow_program,
    shadow_canonical_json,
    shadow_evaluation_id,
    shadow_plan_id,
    shadow_planning_run_id,
    shadow_program_identity,
)

if TYPE_CHECKING:
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
        QualifiedShadowPromotion,
    )


class ShadowEvidenceError(ValueError):
    """Immutable evidence cannot support the claimed prospective experiment."""


def evidence_hash(value: object) -> str:
    return hashlib.sha256(shadow_canonical_json(value).encode()).hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ShadowEvidenceError(message)


def qualified_for_promotion(
    *,
    repository: PostgresShadowChallengerRepository,
    session: Session,
    active: Mapping[str, Any],
    now: datetime,
) -> QualifiedShadowPromotion | None:
    """Revalidate a terminal prospective experiment inside the governor's locks."""
    from swing_trading_assistant.strategy.shadow_planning_replay import verify_planning_run
    from swing_trading_assistant.strategy.shadow_repository import (
        QualifiedShadowPromotion,
        _program_from_row,
    )

    current = _datetime(now).astimezone(UTC)
    if (
        active.get("action") == "FROZEN"
        or active.get("paper_authority") is not True
        or active.get("live_authority") is not False
    ):
        return None
    row = (
        session.execute(
            text("""
        SELECT program.*, assessment.id AS assessment_id,
               assessment.evidence_cutoff, assessment.evidence_hash,
               assessment.status AS assessment_status,
               assessment.reason_codes AS assessment_reasons,
               assessment.metrics AS assessment_metrics,
               assessment.complete AS assessment_complete,
               assessment.promotable AS assessment_promotable,
               assessment.paper_authority AS assessment_paper_authority,
               assessment.live_authority AS assessment_live_authority,
               assessment.source_outcome_hashes
        FROM paper_shadow_challenger_programs program
        JOIN LATERAL (
          SELECT * FROM paper_shadow_challenger_assessments
          WHERE program_id=program.id
          ORDER BY evidence_cutoff DESC, id DESC LIMIT 1
        ) assessment ON true
        WHERE program.strategy_id=:strategy_id AND program.base_strategy_version=:version
          AND program.base_parameter_hash=:parameter_hash AND program.state='FROZEN'
          AND program.lifecycle_version='prospective-shadow-v1'
          AND assessment.status='QUALIFIED'
          AND assessment.evidence_cutoff <= :now
          AND NOT EXISTS (SELECT 1 FROM paper_shadow_challenger_promotions promotion
                          WHERE promotion.program_id=program.id)
        ORDER BY program.frozen_at, program.id LIMIT 1
    """),
            {
                "strategy_id": active["strategy_id"],
                "version": active["version"],
                "parameter_hash": active["parameter_hash"],
                "now": current,
            },
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        # A generation (shadow-generation-v2) winner qualifies only through its
        # sole terminal read under paper-auto-promotion-v3.
        return qualified_generation_promotion(
            repository=repository, session=session, active=active, now=current
        )
    program = _program_from_row(dict(row))
    _require(
        row["program_hash"] == program.program_hash
        and row["paper_authority"] is False
        and row["live_authority"] is False
        and row["assessment_complete"] is True
        and row["assessment_promotable"] is True
        and row["assessment_paper_authority"] is False
        and row["assessment_live_authority"] is False
        and row["assessment_reasons"] == []
        and program.frozen_at < row["evidence_cutoff"] <= current,
        "Stored Shadow program or assessment has invalid identity/authority.",
    )
    _verify_frozen_sources(session, program=program)
    hydrated = repository.assessment_input(
        program_id=program.id,
        now=row["evidence_cutoff"],
        session=session,
    )
    _require(hydrated is not None, "Shadow assessment inputs are unavailable.")
    assert hydrated is not None
    outcomes, context = hydrated
    runs, evaluations, plans = _read_planning_evidence(session, program=program)
    verify_planning_manifest(
        program=program,
        expected_sessions=context.expected_session_dates,
        runs=runs,
        evaluations=evaluations,
        plans=plans,
    )
    _verify_evaluation_sources(session, program=program, evaluations=evaluations)
    for run in runs:
        ledger = repository.planning_commitments(
            program_id=program.id,
            cohort=run.cohort,
            signal_session=run.signal_session,
            as_of=_datetime(run.starting_ledger_snapshot["as_of"]),
            session=session,
        )
        _require(
            ledger.ledger_hash == run.starting_ledger_hash
            and evidence_hash(ledger.ledger_snapshot)
            == evidence_hash(run.starting_ledger_snapshot),
            "Shadow starting portfolio ledger does not reproduce as of planning.",
        )
        verify_planning_run(
            session=session,
            program=program,
            run=run,
            ledger=ledger,
            evaluations=evaluations,
            plans=plans,
        )
    _verify_lifecycles(session, program=program, plans=plans, cutoff=row["evidence_cutoff"])
    metrics = row["assessment_metrics"]
    _require(
        isinstance(metrics, Mapping) and isinstance(metrics.get("safety_context"), Mapping),
        "Shadow assessment lacks its original safety context.",
    )
    safety = metrics["safety_context"]
    _require(
        _datetime(safety["evaluated_at"]) == row["evidence_cutoff"],
        "Shadow assessment cutoff and safety context disagree.",
    )
    # Recompute the original assessment; the governor independently applies fresh
    # post-lock switch safety before activation, not this historical checkpoint.
    context = replace(
        context,
        checkpoint_status=safety["checkpoint_status"],
        checkpoint_observed_at=_datetime(safety["checkpoint_observed_at"]),
        real_paper_open_positions=safety["real_paper_open_positions"],
        real_paper_nonterminal_entries=safety["real_paper_nonterminal_entries"],
        circuit_breaker_open=safety["circuit_breaker_open"],
        concurrency_ambiguous=safety["concurrency_ambiguous"],
    )
    assessment = assess_shadow_promotion(
        program=program,
        outcomes=outcomes,
        context=context,
        now=row["evidence_cutoff"],
    )
    _require(
        assessment.status == "QUALIFIED"
        and assessment.promotable
        and assessment.complete
        and not assessment.reason_codes
        and assessment.evidence_hash == row["evidence_hash"]
        and row["assessment_id"] == uuid.uuid5(uuid.NAMESPACE_URL, assessment.evidence_hash)
        and evidence_hash(assessment.metrics) == evidence_hash(metrics)
        and sorted(row["source_outcome_hashes"])
        == sorted(outcome.outcome_hash for outcome in outcomes),
        "Stored Shadow qualification does not reproduce from complete immutable evidence.",
    )
    return QualifiedShadowPromotion(
        program=program,
        assessment_id=row["assessment_id"],
        assessment=assessment,
        source_trial_id=program.source_trial_id,
        hypothesis_id=program.hypothesis_id,
    )


def _verify_frozen_sources(session: Session, *, program: FrozenShadowProgram) -> None:
    source = (
        session.execute(
            text("""
        SELECT trial.id AS trial_id, trial.hypothesis_id, trial.evaluator_version,
               trial.status, trial.complete, trial.promotable, trial.reason_codes,
               trial.metrics, trial.source_set_hash, trial.trial_hash,
               trial.created_at AS trial_created_at,
               hypothesis.hypothesis, hypothesis.hypothesis_hash,
               hypothesis.complete AS hypothesis_complete,
               hypothesis.executable AS hypothesis_executable,
               hypothesis.base_strategy_id, hypothesis.base_strategy_version,
               hypothesis.base_parameter_hash
        FROM strategy_trials trial
        JOIN strategy_hypotheses hypothesis ON hypothesis.id=trial.hypothesis_id
        WHERE trial.id=:id
    """),
            {"id": program.source_trial_id},
        )
        .mappings()
        .one_or_none()
    )
    _require(source is not None, "Frozen Shadow trial source is missing.")
    assert source is not None
    verify_nomination_source(program=program, source=dict(source))
    origin = (
        session.execute(
            text("""
        SELECT checkpoint.status, checkpoint.broker_observed_at,
               account.equity, account.cash, account.non_marginable_buying_power,
               account.is_complete, account.trading_blocked, account.account_blocked,
               account.trade_suspended_by_user
        FROM paper_broker_checkpoints checkpoint
        JOIN paper_account_observations account ON account.id=checkpoint.account_observation_id
        JOIN portfolios portfolio ON portfolio.id=checkpoint.portfolio_id
        WHERE checkpoint.checkpoint_hash=:hash AND portfolio.portfolio_key='CHAMPION_PAPER'
    """),
            {"hash": program.initial_checkpoint_hash},
        )
        .mappings()
        .one_or_none()
    )
    _require(origin is not None, "Shadow initial balance source is missing.")
    assert origin is not None
    _require(
        origin["status"] == "CLEAR"
        and origin["is_complete"] is True
        and all(
            origin[key] is False
            for key in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
        )
        and 0 <= (program.frozen_at - origin["broker_observed_at"]).total_seconds() <= 600
        and origin["equity"] == program.initial_equity
        and origin["cash"] == program.initial_cash
        and origin["non_marginable_buying_power"] == program.initial_buying_power,
        "Frozen Shadow balances do not match their fresh initial checkpoint.",
    )
    calendar: object = session.execute(
        text("""
        SELECT jsonb_agg(jsonb_build_object(
          'session_date',session_date,'open_at',open_at,'close_at',close_at,
          'source',source,'calendar_version',calendar_version) ORDER BY session_date)
        FROM (SELECT * FROM market_sessions WHERE open_at > :frozen_at
              ORDER BY session_date LIMIT :lookahead) future
    """),
        {"frozen_at": program.frozen_at, "lookahead": LEGACY_CALENDAR_LOOKAHEAD_SESSIONS},
    ).scalar_one()
    window = program.planning_window_sessions
    _require(
        window == LEGACY_HOLDOUT_SESSIONS
        and isinstance(calendar, list)
        and len(calendar) >= LEGACY_MINIMUM_CALENDAR_SESSIONS
        and evidence_hash(calendar) == program.market_calendar_hash
        and calendar[0]["session_date"] == program.holdout_started_on.isoformat()
        and calendar[window - 1]["session_date"] == program.holdout_planning_ends_on.isoformat(),
        "Frozen Shadow calendar or fixed planning window changed.",
    )


def _verify_evaluation_sources(
    session: Session, *, program: FrozenShadowProgram, evaluations: Sequence[ShadowEvaluation]
) -> None:
    rows = (
        session.execute(
            text("""
        SELECT shadow.id AS shadow_id, original.id AS original_id,
               original.instrument_id, original.signal_session, original.decision_hash,
               original.decision_snapshot, strategy.strategy_id, strategy.version,
               strategy.parameter_hash
        FROM paper_shadow_challenger_evaluations shadow
        JOIN strategy_evaluations original ON original.id::text=
            shadow.decision_snapshot->'source_strategy_evaluation'->>'id'
        JOIN strategy_versions strategy ON strategy.id=original.strategy_version_id
        WHERE shadow.program_id=:id
    """),
            {"id": program.id},
        )
        .mappings()
        .all()
    )
    sources = {row["shadow_id"]: row for row in rows}
    _require(len(sources) == len(evaluations), "Shadow source evaluation coverage is incomplete.")
    for evaluation in evaluations:
        source = sources[evaluation.id]
        _require(
            source["instrument_id"] == evaluation.instrument_id
            and source["signal_session"] == evaluation.signal_session
            and source["strategy_id"] == program.strategy_id
            and source["version"] == program.base_strategy_version
            and source["parameter_hash"] == program.base_parameter_hash
            and evidence_hash(source["decision_snapshot"]) == source["decision_hash"]
            and evaluation.decision_snapshot["source_strategy_evaluation"]
            == {
                "id": str(source["original_id"]),
                "decision_hash": source["decision_hash"],
            },
            "Shadow evaluation does not match its immutable source population.",
        )


def _verify_lifecycles(
    session: Session, *, program: FrozenShadowProgram, plans: Sequence[ShadowPlan], cutoff: datetime
) -> None:
    def rows(table: str) -> list[Mapping[str, Any]]:
        # Table names are fixed internal literals below, never user-supplied SQL.
        return [
            dict(row)
            for row in session.execute(
                text(
                    f"SELECT evidence.* FROM {table} evidence "
                    "JOIN paper_shadow_challenger_plans plan ON plan.id=evidence.shadow_plan_id "
                    "WHERE plan.program_id=:id"
                ),
                {"id": program.id},
            )
            .mappings()
            .all()
        ]

    observations = rows("paper_shadow_challenger_observations")
    raw_cycles = rows("paper_shadow_challenger_raw_cycles")
    events = rows("paper_shadow_challenger_lifecycle_events")
    outcomes = rows("paper_shadow_challenger_outcomes")
    claims = [
        dict(row)
        for row in session.execute(
            text("SELECT * FROM paper_shadow_challenger_entry_claims WHERE program_id=:id"),
            {"id": program.id},
        )
        .mappings()
        .all()
    ]
    _require(
        all(row["received_at"] <= cutoff for row in observations)
        and all(row["captured_at"] <= cutoff for row in raw_cycles)
        and all(row["occurred_at"] <= cutoff for row in events),
        "New Shadow evidence arrived after this assessment.",
    )
    verify_entry_claims(
        program=program, plans=plans, claims=claims, events=events, observations=observations
    )
    for plan in plans:
        lifecycle = replay_plan_lifecycle(
            plan=plan,
            raw_cycles=sorted(
                (row for row in raw_cycles if row["shadow_plan_id"] == plan.id),
                key=lambda row: row["sequence"],
            ),
            observations=sorted(
                (row for row in observations if row["shadow_plan_id"] == plan.id),
                key=lambda row: row["sequence"],
            ),
            events=sorted(
                (row for row in events if row["shadow_plan_id"] == plan.id),
                key=lambda row: row["sequence"],
            ),
            claims=claims,
        )
        expected = [row for row in outcomes if row["shadow_plan_id"] == plan.id]
        if lifecycle.state is ShadowPlanState.CLOSED:
            _require(len(expected) == 1, "Closed Shadow plan lacks a unique outcome.")
            verify_closed_outcome(plan=plan, lifecycle=lifecycle, row=expected[0])
        else:
            _require(
                lifecycle.state is ShadowPlanState.CANCELED and not expected,
                "Shadow cohort contains an unresolved or incomplete plan.",
            )


def verify_nomination_source(*, program: FrozenShadowProgram, source: Mapping[str, Any]) -> None:
    """The historical v4 trial can nominate an experiment, never approve it."""
    hypothesis, metrics = source["hypothesis"], source["metrics"]
    _require(
        isinstance(hypothesis, dict) and isinstance(metrics, dict),
        "Missing Shadow nomination source payload.",
    )
    _require(
        not program.is_generation
        and program.hypothesis_id is not None
        and program.source_trial_id is not None,
        "Only a legacy Shadow program has a historical nomination source.",
    )
    assert program.hypothesis_id is not None and program.source_trial_id is not None
    hypothesis_hash = evidence_hash(hypothesis)
    trial_hash = evidence_hash(
        {
            "hypothesis_hash": hypothesis_hash,
            "evaluation_trial_hash": evidence_hash(
                {
                    "source_set_hash": source["source_set_hash"],
                    "metrics": metrics,
                }
            ),
        }
    )
    _require(
        source["hypothesis_id"] == program.hypothesis_id
        and source["trial_id"] == program.source_trial_id
        and source["hypothesis_hash"] == hypothesis_hash
        and source["trial_hash"] == trial_hash == program.historical_evidence_hash
        and source["hypothesis_complete"] is True
        and source["hypothesis_executable"] is False
        and source["base_strategy_id"] == program.strategy_id
        and source["base_strategy_version"] == program.base_strategy_version
        and source["base_parameter_hash"] == program.base_parameter_hash
        and source["trial_created_at"] <= program.frozen_at,
        "Shadow nomination hash, active base, or source authority mismatch.",
    )
    regenerated = nominate_shadow_program(
        ShadowNomination(
            hypothesis_id=program.hypothesis_id,
            source_trial_id=program.source_trial_id,
            strategy_id=program.strategy_id,
            active_strategy_version=program.base_strategy_version,
            active_parameter_hash=program.base_parameter_hash,
            challenger_parameters=hypothesis["parameters"],
            source_evaluator_version=source["evaluator_version"],
            source_status=source["status"],
            source_complete=source["complete"],
            source_promotable=source["promotable"],
            source_reason_codes=tuple(source["reason_codes"]),
            source_metrics=metrics,
            risk_envelope_hash=program.risk_envelope_hash,
            universe_release_hash=program.universe_release_hash,
            market_calendar_hash=program.market_calendar_hash,
            planning_policy_hash=program.planning_policy_hash,
            historical_evidence_hash=trial_hash,
            initial_checkpoint_hash=program.initial_checkpoint_hash,
            initial_equity=program.initial_equity,
            initial_cash=program.initial_cash,
            initial_buying_power=program.initial_buying_power,
            next_market_session=program.holdout_started_on,
            holdout_planning_ends_on=program.holdout_planning_ends_on,
            frozen_at=program.frozen_at,
        )
    )
    _require(regenerated == program, "Shadow program no longer matches its frozen source.")


def _read_planning_evidence(
    session: Session, *, program: FrozenShadowProgram
) -> tuple[tuple[ShadowPlanningRun, ...], tuple[ShadowEvaluation, ...], tuple[ShadowPlan, ...]]:
    # Local import avoids a repository -> qualifier -> repository import cycle.
    from swing_trading_assistant.strategy.shadow_repository import _load_plan

    run_rows = (
        session.execute(
            text(
                "SELECT * FROM paper_shadow_challenger_session_runs "
                "WHERE program_id=:id ORDER BY signal_session,cohort"
            ),
            {"id": program.id},
        )
        .mappings()
        .all()
    )
    runs = []
    for row in run_rows:
        values = {field.name: row[field.name] for field in fields(ShadowPlanningRun)}
        values["cohort"] = ShadowCohort(values["cohort"])
        sensors = values["sensor_bar_hashes"]
        _require(isinstance(sensors, Mapping), "Shadow sensor manifest is malformed.")
        values["sensor_bar_hashes"] = {
            str(symbol): tuple(hashes)
            for symbol, hashes in sensors.items()
            if isinstance(hashes, list)
        }
        for key in ("expected_symbols", "evaluation_hashes", "selected_plan_hashes"):
            values[key] = tuple(values[key])
        run = ShadowPlanningRun(**values)
        _require(run.run_hash == row["run_hash"], "Shadow run hash does not recompute.")
        _require(row["created_at"] > program.frozen_at, "Shadow run predates freeze.")
        runs.append(run)
    evaluation_rows = (
        session.execute(
            text(
                "SELECT * FROM paper_shadow_challenger_evaluations "
                "WHERE program_id=:id ORDER BY signal_session,cohort,symbol"
            ),
            {"id": program.id},
        )
        .mappings()
        .all()
    )
    evaluations = []
    for row in evaluation_rows:
        values = {field.name: row[field.name] for field in fields(ShadowEvaluation)}
        values["cohort"] = ShadowCohort(values["cohort"])
        values["source_bar_hashes"] = tuple(values["source_bar_hashes"])
        evaluations.append(ShadowEvaluation(**values))
        _require(row["created_at"] > program.frozen_at, "Shadow evaluation predates freeze.")
    plan_rows = (
        session.execute(
            text(
                "SELECT * FROM paper_shadow_challenger_plans "
                "WHERE program_id=:id ORDER BY signal_session,cohort,selection_rank"
            ),
            {"id": program.id},
        )
        .mappings()
        .all()
    )
    plans = []
    for row in plan_rows:
        plan = _load_plan(session, row["id"])
        _require(
            row["plan_decision_hash"] == plan.paper_plan.decision_hash
            and row["symbol"] == plan.paper_plan.symbol
            and row["strategy_version"] == plan.paper_plan.strategy_version
            and row["valid_from"] == plan.paper_plan.valid_from
            and row["expires_at"] == plan.paper_plan.expires_at
            and row["paper_authority"] is False
            and row["live_authority"] is False
            and row["created_at"] > program.frozen_at,
            "Shadow plan columns do not match their canonical snapshot.",
        )
        plans.append(plan)
    return tuple(runs), tuple(evaluations), tuple(plans)


def _datetime(value: object) -> datetime:
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    _require(
        result.tzinfo is not None and result.utcoffset() is not None,
        "Naive timestamp in Shadow evidence.",
    )
    return result


def _activation_from_snapshot(value: Mapping[str, Any]) -> ActivationObservation:
    activation_values = dict(value)
    for key in ("observed_at", "quote_at", "last_trade_at"):
        activation_values[key] = _datetime(activation_values[key])
    for key in ("bid", "ask", "last_trade"):
        activation_values[key] = Decimal(str(activation_values[key]))
    for key in ("quote_conditions", "trade_conditions"):
        activation_values[key] = tuple(activation_values[key])
    _require(
        type(activation_values["regular_session_open"]) is bool,
        "Invalid session-open evidence type.",
    )
    return ActivationObservation(**activation_values)


def _raw_cycle_facts(row: Mapping[str, Any]) -> ShadowRawCycleFacts:
    from swing_trading_assistant.strategy.shadow_repository import _entry_interval_from_row

    gates = dict(row["gate_snapshot"])
    health = dict(row["health_snapshot"])
    _require(
        all(type(value) is bool for value in (*gates.values(), *health.values())),
        "Shadow raw-cycle safety evidence is not boolean.",
    )
    return ShadowRawCycleFacts(
        market_session=row["market_session"],
        regular_window_started_at=row["regular_window_started_at"],
        regular_window_ended_at=row["regular_window_ended_at"],
        evidence_cutoff_at=row["evidence_cutoff_at"],
        received_at=row["captured_at"],
        activation=_activation_from_snapshot(row["activation_snapshot"]),
        gates=PaperExecutionGates(**gates),
        worker_healthy=health["worker"],
        broker_healthy=health["broker"],
        reconciliation_healthy=health["reconciliation"],
        checkpoint_hash=row["checkpoint_hash"],
        event_snapshot_current=row["event_snapshot_current"],
        mandatory_event_exit_due=row["mandatory_event_exit_due"],
        event_snapshot_source_at=row["event_snapshot_source_at"],
        event_snapshot_hash=row["event_snapshot_hash"],
        **_entry_interval_from_row(row),
    )


def _verify_raw_cycle(
    *,
    plan: ShadowPlan,
    row: Mapping[str, Any],
    expected_sequence: int,
    previous_raw_cycle_hash: str | None,
) -> ShadowRawCycleFacts:
    facts = _raw_cycle_facts(row)
    raw_value = {
        "schema_version": "prospective-shadow-challenger-v1",
        "shadow_plan_id": str(plan.id),
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "sequence": expected_sequence,
        "previous_raw_cycle_hash": previous_raw_cycle_hash,
        "lifecycle_state_at_capture": row["lifecycle_state_at_capture"],
        "lifecycle_event_hash_at_capture": row["lifecycle_event_hash_at_capture"],
        "facts": asdict(facts),
    }
    digest = evidence_hash(raw_value)
    _require(
        row["sequence"] == expected_sequence
        and row["previous_raw_cycle_hash"] == previous_raw_cycle_hash
        and row["shadow_plan_id"] == plan.id
        and row["program_hash"] == plan.program.program_hash
        and row["cohort"] == plan.cohort.value
        and row["parameter_hash"] == plan.parameter_hash
        and row["plan_decision_hash"] == plan.paper_plan.decision_hash
        and row["raw_cycle_hash"] == digest
        and row["id"] == uuid.uuid5(uuid.NAMESPACE_URL, digest)
        and row["complete"] is True,
        "Shadow raw-cycle identity, chain, or hash does not reproduce.",
    )
    return facts


def observation_from_row(
    row: Mapping[str, Any],
    *,
    plan: ShadowPlan,
    raw_cycle: Mapping[str, Any],
    expected_raw_sequence: int,
    previous_raw_cycle_hash: str | None,
) -> ShadowCycleObservation:
    """Rehydrate one observation from its independently verified raw cycle."""
    raw = _verify_raw_cycle(
        plan=plan,
        row=raw_cycle,
        expected_sequence=expected_raw_sequence,
        previous_raw_cycle_hash=previous_raw_cycle_hash,
    )
    activation = _activation_from_snapshot(row["activation_snapshot"])
    gates = dict(row["gate_snapshot"])
    health = dict(row["health_snapshot"])
    _require(
        all(type(value) is bool for value in (*gates.values(), *health.values())),
        "Shadow safety evidence is not boolean.",
    )
    values = {
        field.name: row[field.name]
        for field in fields(ShadowCycleObservation)
        if field.name
        not in {
            "activation",
            "gates",
            "worker_healthy",
            "broker_healthy",
            "reconciliation_healthy",
            "event_snapshot_source_at",
            "event_snapshot_hash",
            "completed_closes", "completed_closes_at", "completed_closes_expected_at",
            "completed_close_source_hashes", "completed_close_source_times",
        }
    }
    values.update(
        activation=activation,
        gates=PaperExecutionGates(**gates),
        worker_healthy=health["worker"],
        broker_healthy=health["broker"],
        reconciliation_healthy=health["reconciliation"],
        cohort=ShadowCohort(row["cohort"]),
        interval_page_hashes=tuple(row["interval_page_hashes"]),
        interval_event_hashes=tuple(row["interval_event_hashes"]),
        event_snapshot_source_at=(
            None
            if row["settlement_context"]["event_snapshot_source_at"] is None
            else _datetime(row["settlement_context"]["event_snapshot_source_at"])
        ),
        event_snapshot_hash=row["settlement_context"]["event_snapshot_hash"],
    )
    extension = row["settlement_context"]
    values.update(
        completed_closes=tuple(Decimal(str(v)) for v in extension.get("completed_closes", ())),
        completed_closes_at=(None if extension.get("completed_closes_at") is None
                             else _datetime(extension["completed_closes_at"])),
        completed_closes_expected_at=(
            None if extension.get("completed_closes_expected_at") is None
            else _datetime(extension["completed_closes_expected_at"])),
        completed_close_source_hashes=tuple(extension.get("completed_close_source_hashes", ())),
        completed_close_source_times=tuple(
            _datetime(v) for v in extension.get("completed_close_source_times", ())),
    )
    observation = ShadowCycleObservation(**values)
    _require(
        observation.observation_hash == row["observation_hash"]
        and row["id"] == uuid.uuid5(uuid.NAMESPACE_URL, observation.observation_hash)
        and row["provider"] == activation.source
        and row["feed"] == activation.feed
        and row["provider_quote_at"] == activation.quote_at
        and row["provider_trade_at"] == activation.last_trade_at
        and row["bid"] == activation.bid
        and row["ask"] == activation.ask
        and row["last_trade"] == activation.last_trade
        and tuple(row["quote_conditions"]) == activation.quote_conditions
        and tuple(row["trade_conditions"]) == activation.trade_conditions
        and row["created_at"] == observation.received_at
        and row["complete"] is True,
        "Shadow observation hash or denormalized source fields mismatch.",
    )
    settlement = row["settlement_context"]
    _require(
        row["raw_cycle_id"] == raw_cycle["id"]
        and row["raw_cycle_hash"] == raw_cycle["raw_cycle_hash"]
        and row["cycle_key"] == raw_cycle["raw_cycle_hash"]
        and observation.sequence == raw_cycle["sequence"]
        and observation.market_session == raw.market_session
        and observation.regular_window_started_at == raw.regular_window_started_at
        and observation.regular_window_ended_at == raw.regular_window_ended_at
        and observation.evidence_cutoff_at == raw.evidence_cutoff_at
        and observation.activation == raw.activation
        and observation.gates == raw.gates
        and observation.worker_healthy == raw.worker_healthy
        and observation.broker_healthy == raw.broker_healthy
        and observation.reconciliation_healthy == raw.reconciliation_healthy
        and observation.checkpoint_hash == raw.checkpoint_hash
        and settlement["event_snapshot_current"] == raw.event_snapshot_current
        and settlement["mandatory_event_exit_due"] == raw.mandatory_event_exit_due
        and (
            None
            if settlement["event_snapshot_source_at"] is None
            else _datetime(settlement["event_snapshot_source_at"])
        )
        == raw.event_snapshot_source_at
        and settlement["event_snapshot_hash"] == raw.event_snapshot_hash
        and observation.received_at >= raw.received_at,
        "Shadow settlement changed immutable realtime facts or raw-cycle identity.",
    )
    capture_state = ShadowPlanState(raw_cycle["lifecycle_state_at_capture"])
    delayed = capture_state in {ShadowPlanState.OPEN, ShadowPlanState.REDUCED}
    _require(
        (delayed and not raw.interval_complete and observation.interval_complete)
        or (
            not delayed
            and observation.received_at == raw.received_at
            and all(
                getattr(observation, field.name) == getattr(raw, field.name)
                for field in fields(ShadowRawCycleFacts)
                if field.name.startswith("interval_")
            )
            and (not raw.interval_complete or capture_state is ShadowPlanState.ENTRY_PENDING)
        ),
        "Shadow settlement may only add delayed interval evidence and settled_at.",
    )
    return observation


def replay_plan_lifecycle(
    *,
    plan: ShadowPlan,
    raw_cycles: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    claims: Sequence[Mapping[str, Any]],
) -> ShadowLifecycle:
    """Replay every transition, including non-fill expiry and denied entry claims."""
    from swing_trading_assistant.strategy.shadow_repository import (
        _lifecycle_from_value,
        _lifecycle_value,
    )

    lifecycle = ShadowLifecycle()
    previous_event_hash = None
    observation_index = 0
    claimed_at: set[datetime] = set()
    raw_by_id = {row["id"]: row for row in raw_cycles}
    _require(
        len(raw_by_id) == len(raw_cycles) == len(observations),
        "Shadow raw cycles and observations are not one-to-one.",
    )
    previous_raw_hash: str | None = None
    for sequence, raw_row in enumerate(raw_cycles, 1):
        _verify_raw_cycle(
            plan=plan,
            row=raw_row,
            expected_sequence=sequence,
            previous_raw_cycle_hash=previous_raw_hash,
        )
        previous_raw_hash = raw_row["raw_cycle_hash"]
    consumed_raw_ids: set[uuid.UUID] = set()
    for sequence, event in enumerate(events, 1):
        stored = _lifecycle_from_value(event["event_data"])
        _require(
            event["sequence"] == sequence
            and event["previous_event_hash"] == previous_event_hash
            and event["shadow_plan_id"] == plan.id
            and event["program_hash"] == plan.program.program_hash
            and event["cohort"] == plan.cohort.value
            and event["parameter_hash"] == plan.parameter_hash
            and event["plan_decision_hash"] == plan.paper_plan.decision_hash
            and event["state"] == stored.state.value
            and tuple(event["reason_codes"]) == stored.reason_codes,
            "Shadow lifecycle event identity or sequence mismatch.",
        )
        occurred_at = event["occurred_at"]
        if stored.last_sequence == lifecycle.last_sequence:
            _require(
                lifecycle.state in {ShadowPlanState.WAITING, ShadowPlanState.ENTRY_PENDING}
                and occurred_at > plan.paper_plan.expires_at,
                "Shadow non-observation transition is not a valid expiry.",
            )
            rebuilt = replace(
                lifecycle,
                state=ShadowPlanState.CANCELED,
                reason_codes=("SHADOW_PLAN_EXPIRED_WITHOUT_PROVEN_FILL",),
            )
        else:
            _require(observation_index < len(observations), "Missing Shadow observation.")
            row = observations[observation_index]
            observation_index += 1
            source_raw = raw_by_id.get(row["raw_cycle_id"])
            _require(source_raw is not None, "Shadow observation raw-cycle source is missing.")
            assert source_raw is not None
            raw_sequence = int(source_raw["sequence"])
            observation = observation_from_row(
                row,
                plan=plan,
                raw_cycle=source_raw,
                expected_raw_sequence=raw_sequence,
                previous_raw_cycle_hash=(
                    None if raw_sequence == 1 else raw_cycles[raw_sequence - 2]["raw_cycle_hash"]
                ),
            )
            _require(
                source_raw["lifecycle_state_at_capture"] == lifecycle.state.value
                and source_raw["lifecycle_event_hash_at_capture"] == previous_event_hash
                and source_raw["id"] not in consumed_raw_ids,
                "Shadow raw cycle was captured from a different lifecycle or reused.",
            )
            consumed_raw_ids.add(source_raw["id"])
            settlement = row["settlement_context"]
            _require(
                observation.sequence == lifecycle.last_sequence + 1
                and observation.received_at == occurred_at
                and type(settlement["holding_session"]) is int
                and type(settlement["event_snapshot_current"]) is bool
                and type(settlement["mandatory_event_exit_due"]) is bool,
                "Shadow settlement context or event ordering mismatch.",
            )
            close = settlement["highest_complete_close"]
            close_at = settlement["highest_complete_close_at"]
            # W-04: v2 plans record their completed-close coverage; legacy
            # settlements have no such keys and replay exactly as before.
            through_at = settlement.get("complete_close_through_at")
            expected_at = settlement.get("complete_close_expected_at")
            rebuilt = apply_shadow_observation(
                plan=plan,
                lifecycle=lifecycle,
                observation=observation,
                holding_session=settlement["holding_session"],
                highest_complete_close=None if close is None else Decimal(str(close)),
                highest_complete_close_at=None if close_at is None else _datetime(close_at),
                event_snapshot_current=settlement["event_snapshot_current"],
                mandatory_event_exit_due=settlement["mandatory_event_exit_due"],
                complete_close_through_at=(
                    None if through_at is None else _datetime(through_at)
                ),
                complete_close_expected_at=(
                    None if expected_at is None else _datetime(expected_at)
                ),
            )
            if (
                lifecycle.state is ShadowPlanState.WAITING
                and rebuilt.state is ShadowPlanState.ENTRY_PENDING
            ):
                cycle_claims = [
                    claim
                    for claim in claims
                    if claim["cycle_cutoff_at"] == observation.evidence_cutoff_at
                    and claim["cohort"] == plan.cohort.value
                ]
                _require(len(cycle_claims) == 1, "Shadow entry lacks a unique cycle claim.")
                if cycle_claims[0]["chosen_plan_id"] != plan.id:
                    rebuilt = replace(
                        rebuilt,
                        state=ShadowPlanState.WAITING,
                        entry_decided_at=None,
                        reason_codes=("SHADOW_COHORT_CYCLE_ENTRY_ALREADY_CLAIMED",),
                    )
                else:
                    claimed_at.add(observation.evidence_cutoff_at)
        _require(
            evidence_hash(_lifecycle_value(rebuilt)) == evidence_hash(event["event_data"]),
            "Shadow lifecycle does not reproduce from ordered inputs.",
        )
        digest = evidence_hash(
            {
                "plan_id": str(plan.id),
                "sequence": sequence,
                "previous_event_hash": previous_event_hash,
                "state": rebuilt.state.value,
                "event_data": event["event_data"],
                "occurred_at": occurred_at,
            }
        )
        _require(
            event["event_hash"] == digest and event["id"] == uuid.uuid5(uuid.NAMESPACE_URL, digest),
            "Shadow lifecycle hash does not recompute.",
        )
        previous_event_hash = digest
        lifecycle = rebuilt
    _require(observation_index == len(observations), "Unaccounted Shadow observations.")
    _require(
        consumed_raw_ids == set(raw_by_id),
        "Unaccounted Shadow raw cycles.",
    )
    plan_claims = [claim for claim in claims if claim["chosen_plan_id"] == plan.id]
    _require(
        len(plan_claims) == len(claimed_at)
        and {claim["cycle_cutoff_at"] for claim in plan_claims} == claimed_at,
        "Shadow entry claim does not have a matching lifecycle transition.",
    )
    return lifecycle


def verify_entry_claims(
    *,
    program: FrozenShadowProgram,
    plans: Sequence[ShadowPlan],
    claims: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
) -> None:
    """Verify ordered claim snapshots against immutable plan/event identities."""
    by_plan = {str(plan.id): plan for plan in plans}
    by_event = {event["event_hash"]: event for event in events}
    by_observation = {row["observation_hash"]: row for row in observations}
    cycles: set[tuple[str, datetime]] = set()
    chosen_plans: set[uuid.UUID] = set()
    for claim in claims:
        cutoff = claim["cycle_cutoff_at"]
        cohort = claim["cohort"]
        key = (cohort, cutoff)
        chosen = claim["chosen_plan_id"]
        order = claim["selection_order_snapshot"]
        ledger = claim["starting_ledger_snapshot"]
        _require(
            key not in cycles
            and chosen not in chosen_plans
            and isinstance(order, list)
            and isinstance(ledger, list)
            and bool(order)
            and len(order) == len(set(order))
            and str(chosen) in order
            and set(order).issubset(by_plan)
            and evidence_hash(order) == claim["selection_order_hash"]
            and evidence_hash(ledger) == claim["starting_ledger_hash"]
            and [item["plan_id"] for item in ledger] == order
            and claim["program_id"] == program.id
            and claim["paper_authority"] is False
            and claim["live_authority"] is False,
            "Shadow entry claim is duplicated or has invalid source snapshots.",
        )
        cycles.add(key)
        chosen_plans.add(chosen)
        expected_order, expected_ledger = _preclaim_ledger(
            plans=plans,
            claim=claim,
            events=events,
            observations=observations,
        )
        _require(
            order == expected_order and ledger == expected_ledger,
            "Shadow claim omitted or changed its exact preclaim waiting population.",
        )
        selected = [by_plan[identifier] for identifier in order]
        _require(
            selected == sorted(selected, key=lambda p: (p.signal_session, p.selection_rank, p.id))
            and all(
                plan.cohort.value == cohort
                and plan.paper_plan.valid_from <= cutoff <= plan.paper_plan.expires_at
                for plan in selected
            ),
            "Shadow entry claim uses a different plan order or eligibility window.",
        )
        for item in ledger:
            _require(item["state"] == "WAITING", "Shadow entry claim contains nonwaiting plan.")
            event_hash = item["event_hash"]
            observation_hash = item["observation_hash"]
            if event_hash is not None:
                _require(event_hash in by_event, "Shadow claim references missing event.")
                event = by_event[event_hash]
                _require(
                    str(event["shadow_plan_id"]) == item["plan_id"]
                    and event["state"] == "WAITING"
                    and event["occurred_at"] <= claim["created_at"],
                    "Shadow claim event identity/time mismatch.",
                )
            if observation_hash is not None:
                _require(
                    observation_hash in by_observation,
                    "Shadow claim references missing observation.",
                )
                observation = by_observation[observation_hash]
                _require(
                    str(observation["shadow_plan_id"]) == item["plan_id"]
                    and observation["evidence_cutoff_at"] <= cutoff
                    and observation["received_at"] <= claim["created_at"],
                    "Shadow claim observation identity/time mismatch.",
                )
            if order.index(item["plan_id"]) < order.index(str(chosen)):
                _require(
                    observation_hash in by_observation
                    and by_observation[observation_hash]["evidence_cutoff_at"] == cutoff,
                    "Earlier-ranked Shadow plan was not observed in this cycle.",
                )
        digest = evidence_hash(
            {
                "schema_version": "prospective-shadow-challenger-v1",
                "program_hash": program.program_hash,
                "cohort": cohort,
                "cycle_cutoff_at": cutoff,
                "chosen_plan_id": str(chosen),
                "selection_order_hash": claim["selection_order_hash"],
                "starting_ledger_hash": claim["starting_ledger_hash"],
                "paper_authority": False,
                "live_authority": False,
            }
        )
        _require(
            claim["claim_hash"] == digest and claim["id"] == uuid.uuid5(uuid.NAMESPACE_URL, digest),
            "Shadow claim hash does not recompute.",
        )


def _preclaim_ledger(
    *,
    plans: Sequence[ShadowPlan],
    claim: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[dict[str, object]]]:
    """Recover preclaim state using fixed rank plus per-plan observation chains.

    Worker cycles can share one received_at. Earlier-ranked plans have already
        applied this cutoff; chosen/later plans have not. Timestamps alone cannot
        distinguish those causally ordered states.
    """
    cutoff = claim["cycle_cutoff_at"]
    candidates = sorted(
        (
            plan
            for plan in plans
            if plan.cohort.value == claim["cohort"]
            and plan.paper_plan.valid_from <= cutoff <= plan.paper_plan.expires_at
        ),
        key=lambda plan: (plan.signal_session, plan.selection_rank, plan.id),
    )
    chosen = next((plan for plan in candidates if plan.id == claim["chosen_plan_id"]), None)
    _require(chosen is not None, "Claimed Shadow plan is outside its cycle window.")
    assert chosen is not None
    chosen_key = (chosen.signal_session, chosen.selection_rank, chosen.id)
    order, ledger = [], []
    for plan in candidates:
        prior_cycles = sorted(
            (
                row
                for row in observations
                if row["shadow_plan_id"] == plan.id and row["evidence_cutoff_at"] < cutoff
            ),
            key=lambda row: row["sequence"],
        )
        cycle = [
            row
            for row in observations
            if row["shadow_plan_id"] == plan.id and row["evidence_cutoff_at"] == cutoff
        ]
        _require(len(cycle) <= 1, "Ambiguous repeated Shadow cycle cutoff.")
        preceding = (plan.signal_session, plan.selection_rank, plan.id) < chosen_key
        current_hash = None if not cycle else cycle[0]["observation_hash"]
        applicable_events = sorted(
            (
                event
                for event in events
                if event["shadow_plan_id"] == plan.id
                and event["occurred_at"] <= claim["created_at"]
                and (
                    preceding
                    or current_hash is None
                    or event["event_data"].get("last_observation_hash") != current_hash
                )
            ),
            key=lambda event: event["sequence"],
        )
        # Events from a later delayed cutoff may have the same wall-clock receive
        # time; never let those enter the preclaim reconstruction.
        visible_hashes = {row["observation_hash"] for row in prior_cycles}
        if preceding and current_hash is not None:
            visible_hashes.add(current_hash)
        applicable_events = [
            event
            for event in applicable_events
            if event["event_data"].get("last_observation_hash") is None
            or event["event_data"].get("last_observation_hash") in visible_hashes
        ]
        latest = applicable_events[-1] if applicable_events else None
        state = "WAITING" if latest is None else latest["state"]
        if preceding:
            before_current = [
                event
                for event in applicable_events
                if event["event_data"].get("last_observation_hash") != current_hash
            ]
            was_waiting = not before_current or before_current[-1]["state"] == "WAITING"
            if was_waiting:
                _require(
                    bool(cycle)
                    and cycle[0]["complete"] is True
                    and latest is not None
                    and latest["event_data"].get("last_observation_hash") == current_hash
                    and latest["state"] != "ENTRY_PENDING"
                    and "SHADOW_COHORT_CYCLE_ENTRY_ALREADY_CLAIMED" not in latest["reason_codes"],
                    "Earlier-ranked waiting plan was not independently decided first.",
                )
        if state != "WAITING":
            continue
        # The chosen observation is appended immediately before its claim; later
        # plans still expose their predecessor observation at that point.
        visible_observation = (
            cycle[0]
            if (preceding or plan.id == chosen.id) and cycle
            else prior_cycles[-1]
            if prior_cycles
            else None
        )
        order.append(str(plan.id))
        ledger.append(
            {
                "plan_id": str(plan.id),
                "state": "WAITING",
                "event_hash": None if latest is None else latest["event_hash"],
                "observation_hash": None
                if visible_observation is None
                else visible_observation["observation_hash"],
            }
        )
    return order, ledger


def verify_closed_outcome(
    *, plan: ShadowPlan, lifecycle: ShadowLifecycle, row: Mapping[str, Any]
) -> None:
    expected = {
        "plan_id": str(plan.id),
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "entry_at": lifecycle.entry_at,
        "exit_at": lifecycle.exit_at,
        "entry_price": lifecycle.entry_price,
        "exit_price": lifecycle.exit_price,
        "realized_r": lifecycle.realized_r,
        "gross_return": lifecycle.gross_return,
        "maximum_drawdown_r": lifecycle.maximum_drawdown_r,
        "exit_reason": lifecycle.exit_reason,
        "source_event_hashes": lifecycle.source_observation_hashes,
    }
    stored = {key: row[key] for key in expected if key != "plan_id"}
    stored["plan_id"] = str(row["shadow_plan_id"])
    digest = evidence_hash(expected)
    _require(
        lifecycle.state is ShadowPlanState.CLOSED
        and row["complete"] is True
        and digest == evidence_hash(stored) == row["outcome_hash"]
        and row["id"] == uuid.uuid5(uuid.NAMESPACE_URL, digest),
        "Shadow outcome differs from replayed lifecycle arithmetic.",
    )


def verify_planning_manifest(
    *,
    program: FrozenShadowProgram,
    expected_sessions: Sequence[date],
    runs: Sequence[ShadowPlanningRun],
    evaluations: Sequence[ShadowEvaluation],
    plans: Sequence[ShadowPlan],
) -> None:
    """Require exact paired coverage, including rejections and ordered selections.

    The caller additionally verifies each persisted row's hash and authoritative
    source references. Merely passing this manifest check is not qualification.
    """
    _require(
        program.id == shadow_program_identity(program),
        "Shadow program ID does not bind its nomination or generation manifest.",
    )
    sessions = tuple(expected_sessions)
    _require(
        bool(sessions)
        # The program's own frozen admission window (15 legacy, 1,008 generation).
        and len(sessions) == program.planning_window_sessions
        and sessions == tuple(sorted(set(sessions)))
        and sessions[0] == program.holdout_started_on
        and sessions[-1] == program.holdout_planning_ends_on,
        "Shadow fixed planning window is incomplete.",
    )
    expected_keys = {(day, cohort) for day in sessions for cohort in ShadowCohort}
    run_keys = [(run.signal_session, run.cohort) for run in runs]
    _require(
        len(run_keys) == len(expected_keys) and set(run_keys) == expected_keys,
        "Shadow paired run coverage is not exact.",
    )
    _require(
        len({item.id for item in evaluations}) == len(evaluations)
        and len({item.id for item in plans}) == len(plans),
        "Duplicate Shadow evaluation or plan identity.",
    )
    _require(
        all((item.signal_session, item.cohort) in expected_keys for item in evaluations)
        and all((item.signal_session, item.cohort) in expected_keys for item in plans),
        "Shadow evidence extends outside its fixed paired window.",
    )
    by_day: dict[date, ShadowPlanningRun] = {}
    for run in runs:
        _require(
            run.program_id == program.id
            and run.id
            == shadow_planning_run_id(
                program_id=program.id, cohort=run.cohort, signal_session=run.signal_session
            )
            and run.market_calendar_hash == program.market_calendar_hash
            and run.planning_policy_hash == program.planning_policy_hash
            and run.complete is True
            and run.paper_authority is False
            and run.live_authority is False,
            "Shadow run identity or authority mismatch.",
        )
        paired = by_day.setdefault(run.signal_session, run)
        _require(
            paired.expected_symbols == run.expected_symbols
            and paired.universe_release_hash == run.universe_release_hash,
            "BASE and CHALLENGER did not evaluate the same population.",
        )
        _require(
            paired.sensor_bar_hashes == run.sensor_bar_hashes,
            "BASE and CHALLENGER did not use the same exact sensor revisions.",
        )
        selected_evaluations = sorted(
            (
                item
                for item in evaluations
                if item.signal_session == run.signal_session and item.cohort == run.cohort
            ),
            key=lambda item: item.symbol,
        )
        selected_plans = sorted(
            (
                item
                for item in plans
                if item.signal_session == run.signal_session and item.cohort == run.cohort
            ),
            key=lambda item: (item.selection_rank, item.paper_plan.decision_hash),
        )
        _require(
            tuple(item.symbol for item in selected_evaluations) == run.expected_symbols
            and tuple(item.decision_hash for item in selected_evaluations) == run.evaluation_hashes
            and tuple(item.paper_plan.decision_hash for item in selected_plans)
            == run.selected_plan_hashes
            and tuple(item.selection_rank for item in selected_plans)
            == tuple(range(1, len(selected_plans) + 1)),
            "Shadow manifest differs from its evaluations or ordered plans.",
        )
        for evaluation in selected_evaluations:
            _require(
                len(evaluation.source_bar_hashes) == 252,
                "Shadow candidate lineage is not an exact 252-session window.",
            )
            verify_evaluation_identity(program=program, run=run, evaluation=evaluation)
        selected_ids = {item.source_evaluation_id for item in selected_plans}
        _require(
            len(selected_ids) == len(selected_plans)
            and selected_ids
            == {item.id for item in selected_evaluations if item.status == "ACCEPTED"},
            "Shadow accepted evaluations and published plans are not one-to-one.",
        )
        evaluation_by_id = {item.id: item for item in selected_evaluations}
        for plan in selected_plans:
            verify_plan_identity(
                program=program,
                plan=plan,
                evaluation=evaluation_by_id[plan.source_evaluation_id],
            )


def verify_evaluation_identity(
    *, program: FrozenShadowProgram, run: ShadowPlanningRun, evaluation: ShadowEvaluation
) -> None:
    snapshot = evaluation.decision_snapshot
    parameter_hash = (
        program.base_parameter_hash
        if evaluation.cohort is ShadowCohort.BASE
        else program.challenger_parameter_hash
    )
    selection = snapshot.get("shadow_portfolio_selection")
    _require(isinstance(selection, Mapping), "Missing Shadow portfolio selection evidence.")
    assert isinstance(selection, Mapping)
    expected_input = evidence_hash(
        {
            "schema_version": "prospective-shadow-input-v1",
            "program_hash": program.program_hash,
            "cohort": evaluation.cohort.value,
            "parameter_hash": parameter_hash,
            "symbol": evaluation.symbol,
            "signal_session": evaluation.signal_session,
            "effective_regime": snapshot.get("effective_regime"),
            "source_bar_hashes": evaluation.source_bar_hashes,
            "universe_release_hash": run.universe_release_hash,
            "market_calendar_hash": program.market_calendar_hash,
        }
    )
    expected_fields = {
        "schema_version": "prospective-shadow-evaluation-v1",
        "program_hash": program.program_hash,
        "cohort": evaluation.cohort.value,
        "parameter_hash": parameter_hash,
        "symbol": evaluation.symbol,
        "signal_session": evaluation.signal_session.isoformat(),
        "status": evaluation.status,
        "input_hash": expected_input,
        "source_bar_hashes": list(evaluation.source_bar_hashes),
        "universe_release_hash": run.universe_release_hash,
        "market_calendar_hash": program.market_calendar_hash,
        "planning_policy_hash": program.planning_policy_hash,
    }
    _require(
        evaluation.program_id == program.id
        and evaluation.id
        == shadow_evaluation_id(
            program_id=program.id,
            cohort=evaluation.cohort,
            instrument_id=evaluation.instrument_id,
            signal_session=evaluation.signal_session,
        )
        and evaluation.parameter_hash == parameter_hash
        and evaluation.universe_release_hash == run.universe_release_hash
        and evaluation.market_calendar_hash == program.market_calendar_hash
        and evaluation.input_hash == expected_input
        and evidence_hash(snapshot) == evaluation.decision_hash
        and all(snapshot.get(key) == value for key, value in expected_fields.items())
        and selection.get("starting_ledger_hash") == run.starting_ledger_hash
        and selection.get("selected") is (evaluation.status == "ACCEPTED")
        and evaluation.paper_authority is False
        and evaluation.live_authority is False,
        "Shadow evaluation snapshot, input, or source identity mismatch.",
    )


def verify_plan_identity(
    *, program: FrozenShadowProgram, plan: ShadowPlan, evaluation: ShadowEvaluation
) -> None:
    snapshot = plan_snapshot(plan.paper_plan)
    # These derived/state fields are intentionally outside the production plan hash.
    canonical = {
        key: value
        for key, value in snapshot.items()
        if key
        not in {
            "pullback_low",
            "planned_risk",
            "maximum_notional",
            "decision_hash",
            "state",
        }
    }
    paper = plan.paper_plan
    _require(
        plan.program == program
        and plan.id
        == shadow_plan_id(
            program_id=program.id, cohort=plan.cohort, decision_hash=paper.decision_hash
        )
        and evidence_hash(canonical) == paper.decision_hash
        and plan.cohort == evaluation.cohort
        and plan.signal_session == evaluation.signal_session
        and plan.parameter_hash == evaluation.parameter_hash
        and plan.source_evaluation_id == evaluation.id
        and plan.source_evaluation_hash == evaluation.decision_hash
        and plan.universe_release_hash == evaluation.universe_release_hash
        and plan.market_calendar_hash == evaluation.market_calendar_hash
        and paper.symbol == evaluation.symbol
        and paper.planned_risk
        == Decimal(paper.quantity) * (paper.maximum_entry - paper.initial_stop)
        and paper.maximum_notional == Decimal(paper.quantity) * paper.maximum_entry
        and paper.pullback_low == Decimal(paper.exit_lifecycle.pullback_low)
        and paper.state == "PUBLISHED_NO_SUBMISSION"
        and plan.paper_authority is False
        and plan.live_authority is False,
        "Shadow plan snapshot or source evaluation identity mismatch.",
    )


GENERATION_PROMOTION_BLOCKERS = (
    "SHADOW_GENERATION_B0_RESEARCH_REFERENCE",
    "SHADOW_GENERATION_INCUMBENT_CHANGED",
    "SHADOW_GENERATION_EXIT_NOT_CHAMPION_ACTIVATABLE",
)


def generation_promotion_blockers(
    *, manifest_row: Mapping[str, Any], program: FrozenShadowProgram, active: Mapping[str, Any]
) -> tuple[str, ...]:
    """Reasons an ELIGIBLE winner still may not replace the incumbent automatically.

    N-02: when the documented B0 differs from the actual authority archived at
    registration, B0 is a research reference and no winner replaces that
    different incumbent automatically. A changed incumbent is never replaced
    by a comparison against another baseline. An exit policy the Champion
    cannot carry (trailing-dead-money-v2 today) is not activated here.
    """
    from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
    from swing_trading_assistant.strategy.exit_policy import CHAMPION_ACTIVATABLE_EXIT_POLICIES

    reasons: list[str] = []
    if manifest_row["b0_is_research_reference"] is not False:
        reasons.append(GENERATION_PROMOTION_BLOCKERS[0])
    if (
        active.get("parameter_hash") != manifest_row["b0_active_authority_hash"]
        or active.get("version") != manifest_row["b0_active_strategy_version"]
    ):
        reasons.append(GENERATION_PROMOTION_BLOCKERS[1])
    parameters = TrendPullbackParameters.from_mapping(program.challenger_parameters)
    if parameters.exit_policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES:
        reasons.append(GENERATION_PROMOTION_BLOCKERS[2])
    return tuple(reasons)


def qualified_generation_promotion(
    *,
    repository: PostgresShadowChallengerRepository,
    session: Session,
    active: Mapping[str, Any],
    now: datetime,
) -> QualifiedShadowPromotion | None:
    """Rebuild the sole terminal read from immutable evidence before any promotion.

    The stored read and the winner's assessment must reproduce exactly from the
    frozen manifest, the verified members and the stored ledgers at the read's
    own cutoff. Safety, zero-position, cooldown, checkpoint, rollback and freeze
    gates stay with the governor (promotion.py).
    """
    from swing_trading_assistant.strategy.shadow_generation_reads import (
        build_read,
        program_outcome_hashes,
        read_hash,
        variant_assessment,
    )
    from swing_trading_assistant.strategy.shadow_generation_store import (
        load_generation_calendar,
        load_generation_manifest_row,
    )
    from swing_trading_assistant.strategy.shadow_repository import (
        QualifiedShadowPromotion,
        _program_from_row,
    )

    row = (
        session.execute(
            text("""
        SELECT program.*, assessment.id AS assessment_id,
               assessment.evidence_cutoff, assessment.evidence_hash,
               assessment.status AS assessment_status,
               assessment.reason_codes AS assessment_reasons,
               assessment.metrics AS assessment_metrics,
               assessment.complete AS assessment_complete,
               assessment.promotable AS assessment_promotable
        FROM paper_shadow_challenger_programs program
        JOIN LATERAL (
          SELECT * FROM paper_shadow_challenger_assessments
          WHERE program_id=program.id
          ORDER BY evidence_cutoff DESC, id DESC LIMIT 1
        ) assessment ON true
        WHERE program.lifecycle_version='shadow-generation-v2'
          AND program.strategy_id=:strategy_id AND program.base_strategy_version=:version
          AND program.base_parameter_hash=:parameter_hash AND program.state='FROZEN'
          AND assessment.status='QUALIFIED' AND assessment.evidence_cutoff <= :now
          AND NOT EXISTS (SELECT 1 FROM paper_shadow_challenger_promotions promotion
                          WHERE promotion.program_id=program.id)
        ORDER BY program.frozen_at, program.id LIMIT 1
    """),
            {
                "strategy_id": active["strategy_id"],
                "version": active["version"],
                "parameter_hash": active["parameter_hash"],
                "now": now,
            },
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    program = _program_from_row(dict(row))
    _require(
        program.is_generation
        and program.generation_id is not None
        and row["program_hash"] == program.program_hash
        and row["paper_authority"] is False
        and row["live_authority"] is False
        and row["assessment_complete"] is True
        and row["assessment_promotable"] is True
        and row["assessment_reasons"] == [],
        "Stored generation program or assessment has invalid identity/authority.",
    )
    assert program.generation_id is not None
    manifest_row = load_generation_manifest_row(session, generation_id=program.generation_id)
    if generation_promotion_blockers(manifest_row=manifest_row, program=program, active=active):
        return None
    read = (
        session.execute(
            text(
                "SELECT * FROM paper_shadow_generation_reads "
                "WHERE generation_id=:id AND read_kind='TERMINAL'"
            ),
            {"id": program.generation_id},
        )
        .mappings()
        .one_or_none()
    )
    _require(
        read is not None
        and read["status"] == "ELIGIBLE"
        and read["winner"] == program.cohort_label
        and read["session_index"] == program.terminal_session_index
        and read["evidence_cutoff"] == row["evidence_cutoff"],
        "Generation winner lacks its sole ELIGIBLE terminal read.",
    )
    assert read is not None
    market = repository.generation_market
    _require(market is not None, "Generation market source is not configured.")
    assert market is not None
    cutoff = read["evidence_cutoff"]
    _, _, report = build_read(
        session, generation_id=program.generation_id, kind="TERMINAL",
        session_index=int(read["session_index"]), cutoff=cutoff, market=market,
    )
    calendar = load_generation_calendar(session, generation_id=program.generation_id)
    digest = read_hash(manifest_row, calendar, report, cutoff)
    _require(
        digest == read["report_hash"] and report.winner == program.cohort_label,
        "Stored terminal read does not reproduce from immutable generation evidence.",
    )
    assessment = variant_assessment(
        program=program,
        manifest_hash=str(manifest_row["manifest_hash"]),
        terminal_read_hash=digest,
        report=report,
        source_outcome_hashes=program_outcome_hashes(session, program_id=program.id, cutoff=cutoff),
        cutoff=cutoff,
    )
    _require(
        assessment.status == "QUALIFIED"
        and assessment.evidence_hash == row["evidence_hash"]
        and row["assessment_id"] == uuid.uuid5(uuid.NAMESPACE_URL, assessment.evidence_hash)
        and evidence_hash(assessment.metrics) == evidence_hash(row["assessment_metrics"]),
        "Stored generation qualification does not reproduce from its terminal read.",
    )
    return QualifiedShadowPromotion(
        program=program,
        assessment_id=row["assessment_id"],
        assessment=assessment,
        source_trial_id=None,
        hypothesis_id=None,
    )
