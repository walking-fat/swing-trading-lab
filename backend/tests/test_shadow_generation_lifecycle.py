"""W-05 step 2: the long frozen generation lifecycle (N-01).

Full-horizon calendar, admission window and activation tail, descriptive and
terminal read schedule, no second look, early stop, and the daily planner's
generation path (one cohort per program, drift and identity fail closed).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_champion_workflow import FakeSource as _ChampionFakeSource
from test_champion_workflow import _sessions as _champion_sessions

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_ADMISSION_SESSIONS,
    GENERATION_DESCRIPTIVE_READ_INDEXES,
    GENERATION_INITIAL_EQUITY,
    GENERATION_LIFECYCLE_VERSION,
    GENERATION_MATURATION_SESSIONS,
    GENERATION_TERMINAL_SESSION_INDEX,
    FrozenShadowProgram,
    ShadowCohort,
    generation_program_id,
)
from swing_trading_assistant.strategy.shadow_generation import (
    AUTHORITY_IDENTITY_CHANGED,
    CALENDAR_DRIFT,
    DESCRIPTIVE,
    EARLY_STOP,
    GENERATION_SAFETY_STOP,
    GENERATION_SPENDING_STOP,
    READ_EVIDENCE_DELAY,
    TERMINAL,
    GenerationCalendar,
    GenerationIdentityError,
    GenerationSession,
    RecordedRead,
    admission_open,
    completed_sessions,
    due_reads,
    early_stop_index,
    planning_calendar_reasons,
    read_due_at,
    validate_early_stop,
    verify_program_calendar,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ShadowClosePlanInputs,
    ShadowClosePlanner,
    ShadowClosePlanResult,
    ShadowSourceEvaluation,
)

B0 = TrendPullbackParameters(
    pullback_depth_min=Decimal("0.02"),
    exit_policy="conditional-hold-v1",
)
# 251 warm-up sessions, then the 1,070 frozen sessions, then a tail.
DAYS = _champion_sessions(251 + GENERATION_TERMINAL_SESSION_INDEX + 5)
GENERATION_ID = uuid.UUID("50000000-0000-0000-0000-000000000005")


def frozen_calendar(days: tuple[MarketSession, ...] = DAYS) -> GenerationCalendar:
    return GenerationCalendar(
        tuple(
            GenerationSession(item.session_date, item.open_at, item.close_at)
            for item in days[251 : 251 + GENERATION_TERMINAL_SESSION_INDEX]
        )
    )


CALENDAR = frozen_calendar()


def generation_program(
    label: str = "V1",
    *,
    parameters: TrendPullbackParameters | None = None,
    calendar: GenerationCalendar = CALENDAR,
    base_parameter_hash: str = B0.parameter_hash,
) -> FrozenShadowProgram:
    chosen = parameters or replace(B0, exit_policy="trailing-dead-money-v2")
    return FrozenShadowProgram(
        id=generation_program_id(generation_id=GENERATION_ID, cohort_label=label),
        hypothesis_id=None,
        source_trial_id=None,
        strategy_id="champion_trend_pullback",
        base_strategy_version="research-conditional-hold-v1",
        base_parameter_hash=base_parameter_hash,
        challenger_parameter_hash=chosen.parameter_hash,
        challenger_parameters=chosen.as_json_value(),
        risk_envelope_hash="c" * 64,
        universe_release_hash="d" * 64,
        market_calendar_hash=calendar.calendar_hash,
        planning_policy_hash="f" * 64,
        historical_evidence_hash="1" * 64,
        initial_checkpoint_hash="9" * 64,
        initial_equity=GENERATION_INITIAL_EQUITY,
        initial_cash=GENERATION_INITIAL_EQUITY,
        initial_buying_power=GENERATION_INITIAL_EQUITY,
        holdout_started_on=calendar.start_session,
        holdout_planning_ends_on=calendar.admission_end_session,
        frozen_at=calendar.sessions[0].open_at - timedelta(hours=20),
        lifecycle_version=GENERATION_LIFECYCLE_VERSION,
        admission_sessions=GENERATION_ADMISSION_SESSIONS,
        maturation_sessions=GENERATION_MATURATION_SESSIONS,
        terminal_session_index=GENERATION_TERMINAL_SESSION_INDEX,
        descriptive_read_indexes=GENERATION_DESCRIPTIVE_READ_INDEXES,
        frozen_calendar_hash=calendar.calendar_hash,
        generation_id=GENERATION_ID,
        cohort_label=label,
    )


# --- calendar, window, activation tail -------------------------------------


def test_full_horizon_is_1008_admission_plus_62_maturation_sessions() -> None:
    assert GENERATION_ADMISSION_SESSIONS == 1008
    assert GENERATION_MATURATION_SESSIONS == 2 + 60
    assert GENERATION_TERMINAL_SESSION_INDEX == 1070
    assert len(CALENDAR.sessions) == 1070
    assert CALENDAR.session(1).session_date == CALENDAR.start_session
    assert CALENDAR.session(1008).session_date == CALENDAR.admission_end_session
    assert CALENDAR.session(1070).session_date == CALENDAR.terminal_session
    with pytest.raises(GenerationIdentityError):
        GenerationCalendar(CALENDAR.sessions[:-1])
    with pytest.raises(GenerationIdentityError):
        GenerationCalendar((*CALENDAR.sessions[:-1], CALENDAR.sessions[0]))
    # The calendar hash binds every session's date, open and close.
    moved = list(CALENDAR.sessions)
    moved[500] = replace(moved[500], close_at=moved[500].close_at - timedelta(hours=3))
    assert GenerationCalendar(tuple(moved)).calendar_hash != CALENDAR.calendar_hash
    assert GenerationCalendar.from_json(CALENDAR.as_json()) == CALENDAR


def test_admission_is_sessions_1_to_1008_only() -> None:
    assert admission_open(CALENDAR, CALENDAR.session(1).session_date)
    assert admission_open(CALENDAR, CALENDAR.session(1008).session_date)
    assert not admission_open(CALENDAR, CALENDAR.session(1009).session_date)
    assert not admission_open(CALENDAR, CALENDAR.session(1070).session_date)
    assert not admission_open(CALENDAR, CALENDAR.start_session - timedelta(days=1))


def test_activation_tail_of_the_last_admission_session_lies_inside_the_calendar() -> None:
    # A plan signalled on session 1,008 may enter on 1,009 or 1,010 and then hold
    # at most 60 sessions: the latest possible exit is session 1,070.
    last = CALENDAR.session(1008)
    tail = (CALENDAR.session(1009), CALENDAR.session(1010))
    assert planning_calendar_reasons(CALENDAR, signal=last, activation=tail) == ()
    assert GENERATION_TERMINAL_SESSION_INDEX == 1008 + 2 + 60
    drifted = (replace(tail[0], open_at=tail[0].open_at + timedelta(hours=1)), tail[1])
    assert planning_calendar_reasons(CALENDAR, signal=last, activation=drifted) == (
        CALENDAR_DRIFT,
    )
    skipped = (tail[1], CALENDAR.session(1011))
    assert planning_calendar_reasons(CALENDAR, signal=last, activation=skipped) == (
        CALENDAR_DRIFT,
    )


def test_program_carries_its_frozen_calendar_and_own_window() -> None:
    program = generation_program()
    verify_program_calendar(program, CALENDAR)
    assert program.planning_window_sessions == 1008
    assert program.cohorts == (ShadowCohort.CHALLENGER,)
    other = frozen_calendar(DAYS[1:] + DAYS[:1])
    with pytest.raises(GenerationIdentityError):
        verify_program_calendar(program, other)
    with pytest.raises(ValueError):
        replace(program, admission_sessions=15)
    with pytest.raises(ValueError):
        replace(program, initial_equity=Decimal("99999"))
    with pytest.raises(ValueError):
        replace(program, cohort_label="V4")
    with pytest.raises(ValueError):
        replace(program, hypothesis_id=uuid.uuid4())


def test_generation_program_hash_binds_lifecycle_and_identity() -> None:
    program = generation_program()
    assert program.program_hash != replace(program, cohort_label="V2").program_hash
    assert (
        program.program_hash
        != generation_program(base_parameter_hash="e" * 64).program_hash
    )


# --- read schedule: descriptive only, one terminal read, no second look ----


def test_reads_are_due_after_their_sessions_and_only_once() -> None:
    first = read_due_at(CALENDAR, 126)
    assert first == CALENDAR.session(126).close_at + READ_EVIDENCE_DELAY
    assert due_reads(CALENDAR, now=first - timedelta(seconds=1), recorded=()) == ()
    assert due_reads(CALENDAR, now=first, recorded=()) == ((DESCRIPTIVE, 126, first),)
    assert due_reads(
        CALENDAR, now=first, recorded=(RecordedRead(DESCRIPTIVE, 126),)
    ) == ()
    # A late governor still reads each session at its own fixed cutoff.
    late = read_due_at(CALENDAR, 504) + timedelta(days=3)
    assert [item[:2] for item in due_reads(CALENDAR, now=late, recorded=())] == [
        (DESCRIPTIVE, 126), (DESCRIPTIVE, 252), (DESCRIPTIVE, 504),
    ]
    terminal = read_due_at(CALENDAR, 1070)
    assert [item[:2] for item in due_reads(
        CALENDAR,
        now=terminal,
        recorded=tuple(RecordedRead(DESCRIPTIVE, index) for index in (126, 252, 504, 756)),
    )] == [(TERMINAL, 1070)]


def test_no_extension_and_no_second_look_after_a_closing_read() -> None:
    after = read_due_at(CALENDAR, 1070) + timedelta(days=400)
    assert due_reads(CALENDAR, now=after, recorded=(RecordedRead(TERMINAL, 1070),)) == ()
    assert due_reads(CALENDAR, now=after, recorded=(RecordedRead(EARLY_STOP, 300),)) == ()
    # The calendar ends at 1,070: there is no later session to extend into.
    with pytest.raises(IndexError):
        CALENDAR.session(1071)


def test_early_stop_needs_a_safety_or_spending_reason_and_records_last_close() -> None:
    assert validate_early_stop((GENERATION_SAFETY_STOP,)) == (GENERATION_SAFETY_STOP,)
    assert validate_early_stop((GENERATION_SPENDING_STOP, GENERATION_SAFETY_STOP)) == (
        GENERATION_SAFETY_STOP, GENERATION_SPENDING_STOP,
    )
    for codes in ((), ("SHADOW_PROMOTE_EARLY",)):
        with pytest.raises(ValueError):
            validate_early_stop(codes)
    middle = CALENDAR.session(300).close_at + timedelta(minutes=5)
    assert completed_sessions(CALENDAR, now=middle) == 300
    assert early_stop_index(CALENDAR, now=middle) == 300
    assert early_stop_index(CALENDAR, now=CALENDAR.sessions[0].open_at) == 1


# --- daily planner: one cohort per program, drift and identity fail closed --


class _Reached(Exception):
    pass


class _GenerationRepository:
    def __init__(self, programs: tuple[FrozenShadowProgram, ...], calendar: GenerationCalendar):
        self.programs = programs
        self.calendar = calendar
        self.ledgers: list[tuple[uuid.UUID, ShadowCohort]] = []

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]:
        return self.programs

    def active_program(self) -> None:
        return None

    def generation_calendar(self, generation_id: uuid.UUID) -> GenerationCalendar:
        assert generation_id == GENERATION_ID
        return self.calendar

    def completed_planning_pair(self, **values: object) -> None:
        return None

    def planning_commitments(self, **values: object) -> None:
        self.ledgers.append((values["program_id"], values["cohort"]))  # type: ignore[arg-type]
        raise _Reached

    def persist_planning_pair(self, **values: object) -> None:
        raise AssertionError("not reached")


def _inputs(signal_index: int, program: FrozenShadowProgram, **changes: object):
    position = 250 + signal_index  # DAYS[251] is frozen session 1
    days = DAYS
    inputs = ShadowClosePlanInputs(
        source=_ChampionFakeSource({}),
        base_release=replace(
            BASELINE_RELEASE,
            strategy_id=program.strategy_id,
            version=program.base_strategy_version,
            parameter_hash=B0.parameter_hash,
            parameters=B0,
        ),
        symbols=("XYZ",),
        universe_version="test",
        universe_buckets={"XYZ": "core_technology"},
        universe_release_hash=program.universe_release_hash,
        source_evaluations={
            "XYZ": ShadowSourceEvaluation(
                evaluation_id=uuid.uuid4(), instrument_id=uuid.uuid4(), decision_hash="a" * 64
            )
        },
        history_sessions=days[position - 251 : position + 1],
        activation_sessions=(days[position + 1], days[position + 2]),
        portfolio=PortfolioSnapshot(Decimal(1), Decimal(0)),
        now=days[position].close_at + timedelta(minutes=20),
    )
    return replace(inputs, **changes)


@pytest.mark.parametrize("signal_index", [1, 500, 1008])
def test_generation_program_plans_only_its_own_cohort_through_session_1008(
    signal_index: int,
) -> None:
    program = generation_program("V2")
    repository = _GenerationRepository((program,), CALENDAR)
    with pytest.raises(_Reached):
        ShadowClosePlanner(repository).run(_inputs(signal_index, program))
    assert repository.ledgers == [(program.id, ShadowCohort.CHALLENGER)]


@pytest.mark.parametrize("signal_index", [1009, 1040, 1068])
def test_no_admission_after_session_1008(signal_index: int) -> None:
    program = generation_program()
    repository = _GenerationRepository((program,), CALENDAR)
    result = ShadowClosePlanner(repository).run(_inputs(signal_index, program))
    assert result == ShadowClosePlanResult(status="IDLE")
    assert repository.ledgers == []


def test_calendar_drift_fails_closed_without_reading_a_ledger() -> None:
    program = generation_program()
    repository = _GenerationRepository((program,), CALENDAR)
    inputs = _inputs(10, program)
    first, second = inputs.activation_sessions
    drifted = replace(
        inputs, activation_sessions=(replace(first, close_at=first.close_at - timedelta(hours=3)),
                                     second),
    )
    assert ShadowClosePlanner(repository).run(drifted) == ShadowClosePlanResult(
        status="FAILED_CLOSED"
    )
    assert repository.ledgers == []


def test_mid_run_authority_identity_change_fails_closed() -> None:
    program = generation_program()
    repository = _GenerationRepository((program,), CALENDAR)
    inputs = _inputs(10, program)
    other = replace(B0, stop_atr_multiple=Decimal("0.50"))
    changed = replace(
        inputs,
        base_release=replace(
            inputs.base_release, parameter_hash=other.parameter_hash, parameters=other
        ),
    )
    assert ShadowClosePlanner(repository).run(changed).status == "FAILED_CLOSED"
    assert repository.ledgers == []


@pytest.mark.parametrize("change", ["strategy_id", "version", "parameter_hash"])
def test_identity_change_emits_its_reason_code_and_still_fails_closed(change: str) -> None:
    # W-05c: SHADOW_GENERATION_AUTHORITY_IDENTITY_CHANGED is emitted, not just defined.
    program = generation_program("V3")
    repository = _GenerationRepository((program,), CALENDAR)
    inputs = _inputs(10, program)
    other = replace(B0, stop_atr_multiple=Decimal("0.50"))
    values: dict[str, object] = (
        {"parameter_hash": other.parameter_hash, "parameters": other}
        if change == "parameter_hash" else {change: "changed-" + change.replace("_", "-")}
    )
    changed = replace(inputs, base_release=replace(inputs.base_release, **values))
    result = ShadowClosePlanner(repository).run(changed)
    assert result == ShadowClosePlanResult(
        status="FAILED_CLOSED", reason_codes=(AUTHORITY_IDENTITY_CHANGED,)
    )
    assert repository.ledgers == []
    # A source population mismatch still fails closed, without that code.
    population = replace(inputs, source_evaluations={})
    assert ShadowClosePlanner(repository).run(population) == ShadowClosePlanResult(
        status="FAILED_CLOSED"
    )
    assert repository.ledgers == []


def test_a_program_whose_calendar_differs_from_the_manifest_fails_closed() -> None:
    other = frozen_calendar(DAYS[:251] + tuple(
        replace(item, close_at=item.close_at - timedelta(minutes=1)) for item in DAYS[251:]
    ))
    program = generation_program()
    repository = _GenerationRepository((program,), other)
    assert ShadowClosePlanner(repository).run(_inputs(10, program)).status == "FAILED_CLOSED"
    assert repository.ledgers == []


def test_generation_calendar_fixture_is_timezone_aware() -> None:
    assert all(item.open_at.tzinfo is not None for item in CALENDAR.sessions)
    assert CALENDAR.start_session == DAYS[251].session_date
    assert isinstance(CALENDAR.start_session, date)
    assert DAYS[251].open_at > datetime(2025, 1, 1, tzinfo=UTC)
