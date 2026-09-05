from __future__ import annotations

import json
import uuid
from dataclasses import asdict, fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from swing_trading_assistant.execution.paper import ActivationObservation, PaperExecutionGates
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, Regime, SignalCandidate
from swing_trading_assistant.strategy.shadow_challenger import (
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleObservation,
    ShadowEvaluation,
    ShadowLifecycle,
    ShadowPlan,
    ShadowPlanningRun,
    ShadowRawCycleFacts,
    apply_shadow_observation,
    shadow_canonical_json,
    shadow_evaluation_id,
    shadow_plan_id,
    shadow_planning_run_id,
    shadow_program_id,
)
from swing_trading_assistant.strategy.shadow_qualification import (
    ShadowEvidenceError,
    evidence_hash,
    observation_from_row,
    replay_plan_lifecycle,
    verify_planning_manifest,
)


def _manifest() -> tuple[
    FrozenShadowProgram, tuple[ShadowPlanningRun, ...], tuple[ShadowEvaluation, ...]
]:
    hypothesis_id, trial_id = uuid.uuid4(), uuid.uuid4()
    parameters = replace(DEFAULT_PARAMETERS, confirmation_minimum=3)
    signal = date(2026, 9, 8)
    program = FrozenShadowProgram(
        id=shadow_program_id(hypothesis_id=hypothesis_id, source_trial_id=trial_id),
        hypothesis_id=hypothesis_id,
        source_trial_id=trial_id,
        strategy_id="champion_trend_pullback",
        base_strategy_version="1.3.0",
        base_parameter_hash=DEFAULT_PARAMETERS.parameter_hash,
        challenger_parameter_hash=parameters.parameter_hash,
        challenger_parameters=parameters.as_json_value(),
        risk_envelope_hash="a" * 64,
        universe_release_hash="b" * 64,
        market_calendar_hash="c" * 64,
        planning_policy_hash="d" * 64,
        historical_evidence_hash="e" * 64,
        initial_checkpoint_hash="f" * 64,
        initial_equity=Decimal(100000),
        initial_cash=Decimal(100000),
        initial_buying_power=Decimal(100000),
        holdout_started_on=signal,
        holdout_planning_ends_on=signal,
        frozen_at=datetime(2026, 9, 7, 20, tzinfo=UTC),
    )
    runs, evaluations = [], []
    instrument_id = uuid.uuid4()
    ledger = {"test_ledger": True}
    ledger_hash = evidence_hash(ledger)
    for cohort in ShadowCohort:
        parameter = (
            program.base_parameter_hash
            if cohort is ShadowCohort.BASE
            else program.challenger_parameter_hash
        )
        inputs = {
            "schema_version": "prospective-shadow-input-v1",
            "program_hash": program.program_hash,
            "cohort": cohort.value,
            "parameter_hash": parameter,
            "symbol": "XYZ",
            "signal_session": signal,
            "effective_regime": "GREEN",
            "source_bar_hashes": ["1" * 64],
            "universe_release_hash": program.universe_release_hash,
            "market_calendar_hash": program.market_calendar_hash,
        }
        snapshot = {
            **inputs,
            "schema_version": "prospective-shadow-evaluation-v1",
            "signal_session": signal.isoformat(),
            "status": "REJECTED",
            "input_hash": evidence_hash(inputs),
            "planning_policy_hash": program.planning_policy_hash,
            "shadow_portfolio_selection": {
                "starting_ledger_hash": ledger_hash,
                "selected": False,
                "reason_codes": [],
            },
        }
        evaluation = ShadowEvaluation(
            id=shadow_evaluation_id(
                program_id=program.id,
                cohort=cohort,
                instrument_id=instrument_id,
                signal_session=signal,
            ),
            program_id=program.id,
            cohort=cohort,
            instrument_id=instrument_id,
            symbol="XYZ",
            signal_session=signal,
            parameter_hash=parameter,
            input_hash=evidence_hash(inputs),
            decision_hash=evidence_hash(snapshot),
            status="REJECTED",
            decision_snapshot=snapshot,
            source_bar_hashes=("1" * 64,),
            universe_release_hash=program.universe_release_hash,
            market_calendar_hash=program.market_calendar_hash,
        )
        evaluations.append(evaluation)
        runs.append(
            ShadowPlanningRun(
                id=shadow_planning_run_id(
                    program_id=program.id, cohort=cohort, signal_session=signal
                ),
                program_id=program.id,
                cohort=cohort,
                signal_session=signal,
                universe_release_hash=program.universe_release_hash,
                market_calendar_hash=program.market_calendar_hash,
                planning_policy_hash=program.planning_policy_hash,
                starting_ledger_hash=ledger_hash,
                starting_ledger_snapshot=ledger,
                expected_symbols=("XYZ",),
                evaluation_hashes=(evaluation.decision_hash,),
                selected_plan_hashes=(),
            )
        )
    return program, tuple(runs), tuple(evaluations)


def test_exact_paired_manifest_includes_legitimate_rejections() -> None:
    program, runs, evaluations = _manifest()
    verify_planning_manifest(
        program=program,
        expected_sessions=(program.holdout_started_on,),
        runs=runs,
        evaluations=evaluations,
        plans=(),
    )


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_cohort",
        "duplicate_run",
        "missing_evaluation",
        "duplicate_evaluation",
        "different_population",
        "forged_input",
        "forged_snapshot",
        "wrong_instrument_id",
        "different_starting_ledger",
        "accepted_without_plan",
        "unfinished_fixed_window",
    ],
)
def test_manifest_rejects_incomplete_or_forged_evidence(corruption: str) -> None:
    program, runs, evaluations = _manifest()
    if corruption == "missing_cohort":
        runs = runs[:1]
    elif corruption == "duplicate_run":
        runs = (*runs, runs[0])
    elif corruption == "missing_evaluation":
        evaluations = evaluations[:1]
    elif corruption == "duplicate_evaluation":
        evaluations = (*evaluations, evaluations[0])
    elif corruption == "different_population":
        runs = (runs[0], replace(runs[1], expected_symbols=("OTHER",)))
    elif corruption == "forged_input":
        evaluations = (replace(evaluations[0], input_hash="9" * 64), evaluations[1])
    elif corruption == "forged_snapshot":
        evaluations = (
            replace(
                evaluations[0],
                decision_snapshot={
                    **evaluations[0].decision_snapshot,
                    "effective_regime": "RED",
                },
            ),
            evaluations[1],
        )
    elif corruption == "wrong_instrument_id":
        evaluations = (replace(evaluations[0], instrument_id=uuid.uuid4()), evaluations[1])
    elif corruption == "different_starting_ledger":
        ledger = {"changed": True}
        runs = (
            replace(
                runs[0], starting_ledger_hash=evidence_hash(ledger), starting_ledger_snapshot=ledger
            ),
            runs[1],
        )
    elif corruption == "accepted_without_plan":
        old = evaluations[0]
        snapshot = {
            **old.decision_snapshot,
            "status": "ACCEPTED",
            "shadow_portfolio_selection": {
                "starting_ledger_hash": runs[0].starting_ledger_hash,
                "selected": True,
            },
        }
        evaluations = (
            replace(
                old,
                status="ACCEPTED",
                decision_snapshot=snapshot,
                decision_hash=evidence_hash(snapshot),
            ),
            evaluations[1],
        )
        runs = (replace(runs[0], evaluation_hashes=(evaluations[0].decision_hash,)), runs[1])
    elif corruption == "unfinished_fixed_window":
        program = replace(program, holdout_planning_ends_on=date(2026, 9, 28))
    with pytest.raises(ShadowEvidenceError):
        verify_planning_manifest(
            program=program,
            expected_sessions=(program.holdout_started_on,),
            runs=runs,
            evaluations=evaluations,
            plans=(),
        )


def _execution_fixture() -> tuple[ShadowPlan, ShadowCycleObservation]:
    program, _, evaluations = _manifest()
    sessions = tuple(
        MarketSession(
            date(2026, 9, day),
            datetime(2026, 9, day, 13, 30, tzinfo=UTC),
            datetime(2026, 9, day, 20, tzinfo=UTC),
        )
        for day in (9, 10)
    )
    paper = build_paper_trade_plan(
        symbol="XYZ",
        candidate=SignalCandidate(
            pivot_session=date(2026, 9, 4),
            signal_session=date(2026, 9, 8),
            pivot_high=Decimal(100),
            pullback_low=Decimal(95),
            pullback_depth=Decimal("0.05"),
            atr14=Decimal(2),
            confirmation_count=3,
            confirmation_predicates=(True, True, True),
            entry_trigger=Decimal("99.01"),
            maximum_entry=Decimal(100),
            initial_stop=Decimal("94.5"),
        ),
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(Decimal(100000), Decimal(100000)),
        activation_sessions=(sessions[0], sessions[1]),
    )
    assert paper is not None
    plan = ShadowPlan(
        id=shadow_plan_id(
            program_id=program.id, cohort=ShadowCohort.BASE, decision_hash=paper.decision_hash
        ),
        program=program,
        cohort=ShadowCohort.BASE,
        parameter_hash=program.base_parameter_hash,
        signal_session=program.holdout_started_on,
        paper_plan=paper,
        source_evaluation_id=evaluations[0].id,
        source_evaluation_hash=evaluations[0].decision_hash,
        universe_release_hash=program.universe_release_hash,
        market_calendar_hash=program.market_calendar_hash,
        planning_policy_hash=program.planning_policy_hash,
        selection_rank=1,
        portfolio_policy_evidence=PortfolioPolicyEvidence(
            symbol="XYZ",
            bucket="equity",
            sessions=tuple((date(2026, 5, 1) + timedelta(days=i)).isoformat() for i in range(61)),
            closes=tuple(Decimal(100 + i) for i in range(61)),
            bar_content_hashes=tuple(f"{i:064x}" for i in range(61)),
        ),
    )
    cutoff = datetime(2026, 9, 9, 14, tzinfo=UTC)
    observation = ShadowCycleObservation(
        shadow_plan_id=plan.id,
        program_hash=program.program_hash,
        cohort=plan.cohort,
        parameter_hash=plan.parameter_hash,
        plan_decision_hash=paper.decision_hash,
        sequence=1,
        market_session=cutoff.date(),
        regular_window_started_at=paper.valid_from,
        regular_window_ended_at=sessions[0].close_at,
        evidence_cutoff_at=cutoff,
        received_at=cutoff + timedelta(seconds=1),
        activation=ActivationObservation(
            source="ALPACA_MARKET_DATA",
            symbol="XYZ",
            feed="iex",
            observed_at=cutoff,
            last_trade=Decimal(98),
            bid=Decimal("97.99"),
            ask=Decimal("98.01"),
            last_trade_at=cutoff,
            quote_at=cutoff,
            regular_session_open=True,
            quote_conditions=("R",),
            trade_conditions=("@",),
        ),
        gates=PaperExecutionGates(
            provider_connectivity_enabled=True,
            data_eligible=True,
            event_eligible=True,
            research_eligible=True,
            cash_eligible=True,
            exposure_eligible=True,
            broker_policy_eligible=True,
            reconciliation_clean=True,
        ),
        worker_healthy=True,
        broker_healthy=True,
        reconciliation_healthy=True,
        checkpoint_hash=program.initial_checkpoint_hash,
    )
    return plan, observation


def _observation_row(observation: ShadowCycleObservation) -> dict[str, Any]:
    raw = ShadowRawCycleFacts(
        **{
            **{
                field.name: getattr(observation, field.name)
                for field in fields(ShadowRawCycleFacts)
                if field.name not in {"event_snapshot_current", "mandatory_event_exit_due"}
            },
            "event_snapshot_current": True,
            "mandatory_event_exit_due": False,
        }
    )
    return {
        **asdict(observation),
        "cohort": observation.cohort.value,
        "id": uuid.uuid5(uuid.NAMESPACE_URL, observation.observation_hash),
        "observation_hash": observation.observation_hash,
        "cycle_key": evidence_hash(
            {"shadow_plan_id": str(observation.shadow_plan_id), "fact_hash": raw.fact_hash}
        ),
        "activation_snapshot": json.loads(shadow_canonical_json(asdict(observation.activation))),
        "gate_snapshot": asdict(observation.gates),
        "health_snapshot": {"worker": True, "broker": True, "reconciliation": True},
        "settlement_context": {
            "holding_session": 0,
            "highest_complete_close": None,
            "highest_complete_close_at": None,
            "highest_complete_close_hash": None,
            "highest_complete_close_source_at": None,
            "event_snapshot_current": True,
            "mandatory_event_exit_due": False,
        },
        "provider": observation.activation.source,
        "feed": observation.activation.feed,
        "provider_quote_at": observation.activation.quote_at,
        "provider_trade_at": observation.activation.last_trade_at,
        "bid": observation.activation.bid,
        "ask": observation.activation.ask,
        "last_trade": observation.activation.last_trade,
        "quote_conditions": list(observation.activation.quote_conditions),
        "trade_conditions": list(observation.activation.trade_conditions),
        "complete": True,
    }


def _event_row(plan: ShadowPlan, observation: ShadowCycleObservation) -> dict[str, Any]:
    result = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=observation,
        holding_session=0,
        event_snapshot_current=True,
    )
    payload = json.loads(shadow_canonical_json(asdict(result)))
    digest = evidence_hash(
        {
            "plan_id": str(plan.id),
            "sequence": 1,
            "previous_event_hash": None,
            "state": result.state.value,
            "event_data": payload,
            "occurred_at": observation.received_at,
        }
    )
    return {
        "id": uuid.uuid5(uuid.NAMESPACE_URL, digest),
        "shadow_plan_id": plan.id,
        "sequence": 1,
        "previous_event_hash": None,
        "event_hash": digest,
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "state": result.state.value,
        "reason_codes": list(result.reason_codes),
        "event_data": payload,
        "occurred_at": observation.received_at,
    }


def test_observation_roundtrip_and_replay_survive_postgres_numeric_scale() -> None:
    plan, observation = _execution_fixture()
    row = _observation_row(observation)
    row["bid"] = row["bid"].quantize(Decimal("0.00000001"))
    assert observation_from_row(row) == observation
    result = replay_plan_lifecycle(
        plan=plan, observations=(row,), events=(_event_row(plan, observation),), claims=()
    )
    assert result.state.value == "WAITING"
    assert result.last_sequence == 1
    assert (
        replace(plan.program, initial_equity=Decimal("100000.00000000")).program_hash
        == plan.program.program_hash
    )


@pytest.mark.parametrize(
    "corruption",
    [
        "bid",
        "activation",
        "gate",
        "cycle",
        "event_result",
        "missing_observation",
        "extra_observation",
    ],
)
def test_replay_rejects_changed_inputs_and_unexplained_results(corruption: str) -> None:
    plan, observation = _execution_fixture()
    row, event = _observation_row(observation), _event_row(plan, observation)
    observations = (row,)
    if corruption == "bid":
        row["bid"] = Decimal(999)
    elif corruption == "activation":
        row["activation_snapshot"]["ask"] = "80"
    elif corruption == "gate":
        row["gate_snapshot"]["data_eligible"] = False
    elif corruption == "cycle":
        row["cycle_key"] = "a" * 64
    elif corruption == "event_result":
        event["event_data"]["realized_pnl"] = "9000"
    elif corruption == "missing_observation":
        observations = ()
    else:
        observations = (row, row)
    with pytest.raises(ShadowEvidenceError):
        replay_plan_lifecycle(plan=plan, observations=observations, events=(event,), claims=())
