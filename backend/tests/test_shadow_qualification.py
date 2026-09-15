from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import asdict, fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import Mock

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
    ShadowPlanState,
    ShadowRawCycleFacts,
    apply_shadow_observation,
    shadow_canonical_json,
    shadow_evaluation_id,
    shadow_plan_id,
    shadow_planning_run_id,
    shadow_program_id,
)
from swing_trading_assistant.strategy.shadow_planning_replay import (
    _authoritative_population,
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
    sessions = tuple(signal + timedelta(days=index) for index in range(15))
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
        holdout_planning_ends_on=sessions[-1],
        frozen_at=datetime(2026, 9, 7, 20, tzinfo=UTC),
    )
    runs, evaluations = [], []
    instrument_id = uuid.uuid4()
    ledger = {"test_ledger": True}
    ledger_hash = evidence_hash(ledger)
    sensor_bar_hashes = {
        symbol: tuple(f"{offset + index:064x}" for index in range(252))
        for offset, symbol in ((1, "SPY"), (1001, "QQQ"), (2001, "XLK"))
    }
    candidate_bar_hashes = tuple(f"{3001 + index:064x}" for index in range(252))
    for session in sessions:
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
                "signal_session": session,
                "effective_regime": "GREEN",
                "source_bar_hashes": list(candidate_bar_hashes),
                "universe_release_hash": program.universe_release_hash,
                "market_calendar_hash": program.market_calendar_hash,
            }
            snapshot = {
                **inputs,
                "schema_version": "prospective-shadow-evaluation-v1",
                "signal_session": session.isoformat(),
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
                    signal_session=session,
                ),
                program_id=program.id,
                cohort=cohort,
                instrument_id=instrument_id,
                symbol="XYZ",
                signal_session=session,
                parameter_hash=parameter,
                input_hash=evidence_hash(inputs),
                decision_hash=evidence_hash(snapshot),
                status="REJECTED",
                decision_snapshot=snapshot,
                source_bar_hashes=candidate_bar_hashes,
                universe_release_hash=program.universe_release_hash,
                market_calendar_hash=program.market_calendar_hash,
            )
            evaluations.append(evaluation)
            runs.append(
                ShadowPlanningRun(
                    id=shadow_planning_run_id(
                        program_id=program.id, cohort=cohort, signal_session=session
                    ),
                    program_id=program.id,
                    cohort=cohort,
                    signal_session=session,
                    universe_release_hash=program.universe_release_hash,
                    market_calendar_hash=program.market_calendar_hash,
                    planning_policy_hash=program.planning_policy_hash,
                    starting_ledger_hash=ledger_hash,
                    starting_ledger_snapshot=ledger,
                    sensor_bar_hashes=sensor_bar_hashes,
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
        expected_sessions=tuple(
            program.holdout_started_on + timedelta(days=index) for index in range(15)
        ),
        runs=runs,
        evaluations=evaluations,
        plans=(),
    )


@pytest.mark.parametrize("unavailable_coverage", [False, True])
def test_authoritative_replay_rejects_tampered_or_unavailable_release_snapshot(
    unavailable_coverage: bool,
) -> None:
    program, runs, _ = _manifest()
    symbols = [f"S{index:03d}" for index in range(100)]
    snapshot = {
        "schema_version": "1.0",
        "policy_version": "paper-research-dynamic-100-v1",
        "signal_session": runs[0].signal_session.isoformat(),
        "base_universe_version": "reviewed-core-v1",
        "target_size": 100,
        "core_symbols": symbols,
        "dynamic_members": [],
        "paper_authority": True,
        "live_authority": False,
    }
    decision_hash = evidence_hash(snapshot)
    release = {
        "policy_version": snapshot["policy_version"],
        "signal_session": runs[0].signal_session,
        "base_universe_version": snapshot["base_universe_version"],
        "target_size": 100,
        "core_count": 100,
        "dynamic_count": 0,
        "decision_hash": decision_hash,
        "selection_snapshot": {**snapshot, "core_symbols": list(reversed(symbols))},
        "paper_authority": True,
        "live_authority": False,
        "complete": True,
        "created_at": program.frozen_at,
    }
    if unavailable_coverage:
        snapshot.update({
            "policy_version": "paper-research-dynamic-100-v2",
            "selection_processing_complete": True, "nomination_coverage_complete": False,
            "unavailable_nominations": [{
                "nomination_id": "91acbc47-6268-4749-8233-7e2e5b73f565", "symbol": "MISSING",
                "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
            }],
        })
        decision_hash = evidence_hash(snapshot)
        release.update({
            "policy_version": snapshot["policy_version"], "selection_snapshot": snapshot,
            "decision_hash": decision_hash, "complete": False, "operational_usable": True,
        })
    mapped = Mock()
    mapped.one_or_none.return_value = release
    result = Mock()
    result.mappings.return_value = mapped
    session = Mock()
    session.execute.return_value = result
    with pytest.raises(ShadowEvidenceError, match="release does not reproduce"):
        _authoritative_population(
            session=session,
            program=program,
            run=replace(runs[0], universe_release_hash=decision_hash),
            cutoff=program.frozen_at + timedelta(minutes=1),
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
        "different_sensor_lineage",
        "short_candidate_lineage",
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
    elif corruption == "different_sensor_lineage":
        sensors = dict(runs[1].sensor_bar_hashes)
        sensors["SPY"] = ("9" * 64, *sensors["SPY"][1:])
        runs = (runs[0], replace(runs[1], sensor_bar_hashes=sensors), *runs[2:])
    elif corruption == "short_candidate_lineage":
        old = evaluations[0]
        short_hashes = old.source_bar_hashes[:-1]
        inputs = {
            "schema_version": "prospective-shadow-input-v1",
            "program_hash": program.program_hash,
            "cohort": old.cohort.value,
            "parameter_hash": old.parameter_hash,
            "symbol": old.symbol,
            "signal_session": old.signal_session,
            "effective_regime": old.decision_snapshot["effective_regime"],
            "source_bar_hashes": short_hashes,
            "universe_release_hash": old.universe_release_hash,
            "market_calendar_hash": old.market_calendar_hash,
        }
        snapshot = {
            **old.decision_snapshot,
            "source_bar_hashes": list(short_hashes),
            "input_hash": evidence_hash(inputs),
        }
        changed = replace(
            old,
            source_bar_hashes=short_hashes,
            input_hash=evidence_hash(inputs),
            decision_snapshot=snapshot,
            decision_hash=evidence_hash(snapshot),
        )
        evaluations = (changed, *evaluations[1:])
        runs = (replace(runs[0], evaluation_hashes=(changed.decision_hash,)), *runs[1:])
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
            expected_sessions=tuple(
                date(2026, 9, 8) + timedelta(days=index) for index in range(15)
            ),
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


def _raw_cycle_row(plan: ShadowPlan, observation: ShadowCycleObservation) -> dict[str, Any]:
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
    payload = {
        "schema_version": "prospective-shadow-challenger-v1",
        "shadow_plan_id": str(plan.id),
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "sequence": 1,
        "previous_raw_cycle_hash": None,
        "lifecycle_state_at_capture": ShadowPlanState.WAITING.value,
        "lifecycle_event_hash_at_capture": None,
        "facts": asdict(raw),
    }
    raw_hash = evidence_hash(payload)
    return {
        "id": uuid.uuid5(uuid.NAMESPACE_URL, raw_hash),
        "shadow_plan_id": plan.id,
        "sequence": 1,
        "previous_raw_cycle_hash": None,
        "raw_cycle_hash": raw_hash,
        "program_hash": plan.program.program_hash,
        "cohort": plan.cohort.value,
        "parameter_hash": plan.parameter_hash,
        "plan_decision_hash": plan.paper_plan.decision_hash,
        "lifecycle_state_at_capture": ShadowPlanState.WAITING.value,
        "lifecycle_event_hash_at_capture": None,
        "market_session": raw.market_session,
        "regular_window_started_at": raw.regular_window_started_at,
        "regular_window_ended_at": raw.regular_window_ended_at,
        "evidence_cutoff_at": raw.evidence_cutoff_at,
        "captured_at": raw.received_at,
        "activation_snapshot": json.loads(shadow_canonical_json(asdict(raw.activation))),
        "gate_snapshot": asdict(raw.gates),
        "health_snapshot": {"worker": True, "broker": True, "reconciliation": True},
        "checkpoint_hash": raw.checkpoint_hash,
        "event_snapshot_current": raw.event_snapshot_current,
        "mandatory_event_exit_due": raw.mandatory_event_exit_due,
        "event_snapshot_source_at": raw.event_snapshot_source_at,
        "event_snapshot_hash": raw.event_snapshot_hash,
        "complete": True,
    }


def _observation_row(
    observation: ShadowCycleObservation, raw_cycle: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        **asdict(observation),
        "cohort": observation.cohort.value,
        "id": uuid.uuid5(uuid.NAMESPACE_URL, observation.observation_hash),
        "observation_hash": observation.observation_hash,
        "raw_cycle_id": raw_cycle["id"],
        "raw_cycle_hash": raw_cycle["raw_cycle_hash"],
        "cycle_key": raw_cycle["raw_cycle_hash"],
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
            "event_snapshot_source_at": None,
            "event_snapshot_hash": None,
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
        "created_at": observation.received_at,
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
    raw = _raw_cycle_row(plan, observation)
    row = _observation_row(observation, raw)
    row["bid"] = row["bid"].quantize(Decimal("0.00000001"))
    assert observation_from_row(
        row,
        plan=plan,
        raw_cycle=raw,
        expected_raw_sequence=1,
        previous_raw_cycle_hash=None,
    ) == observation
    result = replay_plan_lifecycle(
        plan=plan,
        raw_cycles=(raw,),
        observations=(row,),
        events=(_event_row(plan, observation),),
        claims=(),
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
        "raw_hash",
        "raw_checkpoint",
        "raw_link",
        "settlement_event",
        "event_result",
        "missing_observation",
        "extra_observation",
    ],
)
def test_replay_rejects_changed_inputs_and_unexplained_results(corruption: str) -> None:
    plan, observation = _execution_fixture()
    raw = _raw_cycle_row(plan, observation)
    row, event = _observation_row(observation, raw), _event_row(plan, observation)
    observations = (row,)
    if corruption == "bid":
        row["bid"] = Decimal(999)
    elif corruption == "activation":
        row["activation_snapshot"]["ask"] = "80"
    elif corruption == "gate":
        row["gate_snapshot"]["data_eligible"] = False
    elif corruption == "cycle":
        row["cycle_key"] = "a" * 64
    elif corruption == "raw_hash":
        raw["raw_cycle_hash"] = "a" * 64
    elif corruption == "raw_checkpoint":
        raw["checkpoint_hash"] = "a" * 64
    elif corruption == "raw_link":
        row["raw_cycle_id"] = uuid.uuid4()
    elif corruption == "settlement_event":
        row["settlement_context"]["mandatory_event_exit_due"] = True
    elif corruption == "event_result":
        event["event_data"]["realized_pnl"] = "9000"
    elif corruption == "missing_observation":
        observations = ()
    else:
        observations = (row, row)
    with pytest.raises(ShadowEvidenceError):
        replay_plan_lifecycle(
            plan=plan,
            raw_cycles=(raw,),
            observations=observations,
            events=(event,),
            claims=(),
        )


def test_observation_cannot_coherently_rehash_changed_realtime_checkpoint() -> None:
    plan, observation = _execution_fixture()
    raw = _raw_cycle_row(plan, observation)
    changed = replace(observation, checkpoint_hash="a" * 64)
    row = _observation_row(changed, raw)

    with pytest.raises(ShadowEvidenceError, match="immutable realtime facts"):
        observation_from_row(
            row,
            plan=plan,
            raw_cycle=raw,
            expected_raw_sequence=1,
            previous_raw_cycle_hash=None,
        )
