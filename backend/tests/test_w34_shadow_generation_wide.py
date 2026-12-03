"""W-34 item 6: every Generation-1 program plans on the same wide release.

All four programs of a generation read one daily production release (the
planner passes one ``ShadowClosePlanInputs`` to every program), size with their
signed 15-v2 envelope whatever the Champion switch says, and record each
capacity rejection per program with its reason in the Shadow evaluation.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from test_champion_workflow import FakeSource, _candidate_response, _sensor_response
from test_entry_portfolio_policy_gate import _evidence
from test_shadow_generation_lifecycle import (
    B0,
    CALENDAR,
    GENERATION_ID,
    _inputs,
    generation_program,
)

import swing_trading_assistant.paper_universe as paper_universe
import swing_trading_assistant.portfolio_policy as portfolio_policy
from swing_trading_assistant.portfolio_policy import PAPER_DATA_VOLUME_15_SLOT_POLICY
from swing_trading_assistant.strategy.shadow_challenger import (
    FrozenShadowProgram,
    ShadowCohort,
    ShadowPlanningCommitments,
    _hash,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ShadowClosePlanner,
    ShadowSourceEvaluation,
)

V2 = PAPER_DATA_VOLUME_15_SLOT_POLICY.version
RELEASE_HASH = "e" * 64
SYMBOLS = tuple(f"W{index:03d}" for index in range(300))
CANDIDATES = frozenset(SYMBOLS[:20])


class _Repository:
    def __init__(self, programs: tuple[FrozenShadowProgram, ...], *, seeded: int) -> None:
        self.programs = programs
        self.seeded = seeded
        self.runs: list[object] = []
        self.evaluations: list[object] = []
        self.plans: list[object] = []

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]:
        return self.programs

    def active_program(self) -> None:
        return None

    def generation_calendar(self, generation_id: uuid.UUID):  # type: ignore[no-untyped-def]
        assert generation_id == GENERATION_ID
        return CALENDAR

    def completed_planning_pair(self, **values: object) -> None:
        return None

    def planning_commitments(self, **values: object) -> ShadowPlanningCommitments:
        evidence = tuple(_evidence(f"H{index:02d}", f"held_{index:02d}") for index in range(
            self.seeded
        ))
        snapshot = {"program": str(values["program_id"]), "seeded": self.seeded}
        return ShadowPlanningCommitments(
            program_id=values["program_id"],  # type: ignore[arg-type]
            cohort=values["cohort"],  # type: ignore[arg-type]
            as_of_session=values["signal_session"],  # type: ignore[arg-type]
            active_plan_ids=tuple(uuid.UUID(int=index + 1) for index in range(self.seeded)),
            active_plan_count=self.seeded,
            committed_risk=Decimal("100") * self.seeded,
            committed_notional=Decimal("1000") * self.seeded,
            equity=Decimal("100000"),
            available_cash=Decimal("100000") - Decimal("1000") * self.seeded,
            available_buying_power=Decimal("100000") - Decimal("1000") * self.seeded,
            policy_evidence=evidence,
            ledger_snapshot=snapshot,
            ledger_hash=_hash(snapshot),
        )

    def persist_planning_pair(self, **values: object) -> tuple[int, int]:
        self.runs.extend(values["runs"])  # type: ignore[arg-type]
        self.evaluations.extend(values["evaluations"])  # type: ignore[arg-type]
        self.plans.extend(values["plans"])  # type: ignore[arg-type]
        return 0, len(values["plans"])  # type: ignore[arg-type]


def _programs() -> tuple[FrozenShadowProgram, ...]:
    return (
        generation_program("B0", parameters=B0),
        generation_program("V1"),
        generation_program("V2", parameters=replace(B0, pullback_depth_min=Decimal("0.03"))),
        generation_program("V3", parameters=replace(B0, pullback_depth_min=Decimal("0.04"))),
    )


def _wide_inputs(program: FrozenShadowProgram):  # type: ignore[no-untyped-def]
    base = _inputs(500, program)
    history = base.history_sessions
    responses = {
        **{symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")},
        **{
            symbol: (
                _candidate_response(symbol, history)
                if symbol in CANDIDATES else _sensor_response(symbol, history)
            )
            for symbol in SYMBOLS
        },
    }
    return replace(
        base,
        source=FakeSource(responses),
        symbols=SYMBOLS,
        universe_version=f"paper-research-dynamic-300-v1:{RELEASE_HASH[:12]}",
        universe_buckets={symbol: "dynamic_candidate" for symbol in SYMBOLS},
        universe_release_hash=RELEASE_HASH,
        source_evaluations={
            symbol: ShadowSourceEvaluation(
                evaluation_id=uuid.uuid5(uuid.NAMESPACE_URL, symbol),
                instrument_id=uuid.uuid5(uuid.NAMESPACE_DNS, symbol),
                decision_hash="a" * 64,
            )
            for symbol in SYMBOLS
        },
    )


@pytest.fixture
def switches_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every Champion switch in the past (W-36 adds 40-v5): Shadow must not follow any.
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2000, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2000, 1, 1))
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2000, 1, 1))


def test_all_programs_plan_the_same_wide_release_with_signed_sizing(switches_on: None) -> None:
    programs = _programs()
    repository = _Repository(programs, seeded=0)
    inputs = _wide_inputs(programs[0])
    result = ShadowClosePlanner(repository).run(inputs)  # type: ignore[arg-type]
    assert result.status == "COMPLETE"
    runs = repository.runs
    assert len(runs) == 4
    assert {run.program_id for run in runs} == {program.id for program in programs}  # type: ignore[attr-defined]
    assert {run.universe_release_hash for run in runs} == {RELEASE_HASH}  # type: ignore[attr-defined]
    assert {run.expected_symbols for run in runs} == {tuple(sorted(SYMBOLS))}  # type: ignore[attr-defined]
    assert {run.cohort for run in runs} == {ShadowCohort.CHALLENGER}  # type: ignore[attr-defined]
    assert len(repository.evaluations) == 4 * 300
    assert repository.plans
    assert {plan.paper_plan.portfolio_policy_version for plan in repository.plans} == {V2}  # type: ignore[attr-defined]
    for evaluation in repository.evaluations:
        selection = evaluation.decision_snapshot["evaluation"]["decision_snapshot"].get(  # type: ignore[attr-defined]
            "portfolio_selection"
        )
        if selection is not None:
            assert selection["policy_version"] == V2
            assert selection["limits"] == PAPER_DATA_VOLUME_15_SLOT_POLICY.limits_snapshot()


def test_capacity_rejections_are_recorded_per_program_with_their_reason(
    switches_on: None,
) -> None:
    programs = _programs()
    repository = _Repository(programs, seeded=15)  # the signed 15 slots are full
    ShadowClosePlanner(repository).run(_wide_inputs(programs[0]))  # type: ignore[arg-type]
    assert repository.plans == []
    skipped = [
        evaluation for evaluation in repository.evaluations
        if evaluation.status == "CAPACITY_SKIPPED"  # type: ignore[attr-defined]
    ]
    assert skipped
    by_program: dict[uuid.UUID, int] = {}
    for evaluation in skipped:
        record = evaluation.decision_snapshot["shadow_portfolio_selection"]  # type: ignore[attr-defined]
        assert "PORTFOLIO_SLOT_LIMIT" in record["reason_codes"]
        assert record["selected"] is False and record["selection_rank"] is None
        by_program[evaluation.program_id] = by_program.get(evaluation.program_id, 0) + 1  # type: ignore[attr-defined]
    assert set(by_program) == {program.id for program in programs}


def test_shadow_programs_keep_the_half_yellow_multiplier(
    switches_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.strategy.champion_v1 import Regime
    from swing_trading_assistant.strategy.shadow_runtime import RESEARCH_STARTING_CAPITAL
    from swing_trading_assistant.workflows import champion_daily

    monkeypatch.setattr(champion_daily, "effective_regime", lambda *_: Regime.YELLOW)
    programs = _programs()
    repository = _Repository(programs, seeded=0)
    ShadowClosePlanner(repository).run(_wide_inputs(programs[0]))  # type: ignore[arg-type]
    assert repository.plans
    expected = RESEARCH_STARTING_CAPITAL * Decimal("0.005") * Decimal("0.50")
    for plan in repository.plans:
        paper_plan = plan.paper_plan  # type: ignore[attr-defined]
        assert paper_plan.effective_regime is Regime.YELLOW
        assert paper_plan.portfolio_policy_version == V2
        assert paper_plan.risk_budget == expected
