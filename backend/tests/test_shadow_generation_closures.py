"""W-05b: the N-09 closure amendment to the Shadow generation lifecycle.

Synthetic fixtures (N-09 item 6): the closure evidence record and its refusals;
planning, activation and admission by ORIGINAL index; the one actual-session
grid shared by B0/V1/V2/V3 and QQQ; first, middle and terminal closures;
original index 1,008 closed; a closure in the last 62 indexes with an
unresolved plan; five versus six closures; unavailable calendar/bar data not
exempted; distributions and DTB3 gap accrual not lost; the unchanged read
cutoff; evidence dated after a cutoff ignored.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from test_shadow_generation_lifecycle import (
    CALENDAR,
    GENERATION_ID,
    _GenerationRepository,
    _inputs,
    _Reached,
    generation_program,
)
from test_shadow_generation_lifecycle import DAYS as LIFECYCLE_DAYS
from test_shadow_generation_reads import (
    DATES,
    PROGRAMS,
    _complete_programs,
    _evidence,
    _Family,
    _market,
    _never,
    _trade,
)

from swing_trading_assistant.strategy import core_satellite
from swing_trading_assistant.strategy import evidence_stats as es
from swing_trading_assistant.strategy.paper_autopilot import V3_UNRESOLVED_OUTCOMES
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_INITIAL_EQUITY,
    FrozenShadowProgram,
    ShadowCohort,
)
from swing_trading_assistant.strategy.shadow_generation import (
    CALENDAR_DRIFT,
    DESCRIPTIVE,
    READ_EVIDENCE_DELAY,
    TERMINAL,
    GenerationCalendar,
    GenerationSession,
    actual_sessions_after,
    admission_open,
    canonical_hash,
    planning_calendar_reasons,
    read_due_at,
)
from swing_trading_assistant.strategy.shadow_generation_closures import (
    CLOSURE_CALENDAR_DRIFT,
    CLOSURE_CALENDAR_RESPONSE_FAILED,
    CLOSURE_CALENDAR_RESPONSE_INCOMPLETE,
    CLOSURE_CONFLICT,
    CLOSURE_DATE_IS_SESSION,
    CLOSURE_EVIDENCE_AFTER_CUTOFF,
    CLOSURE_EVIDENCE_HASH_MISMATCH,
    CLOSURE_GENERATION_CLOSED,
    CLOSURE_LIMIT_EXCEEDED,
    CLOSURE_NOT_FROZEN_SESSION,
    CLOSURE_NOTICE_MISSING,
    MAXIMUM_CONFIRMED_CLOSURES,
    ClosureEvidence,
    ClosureRefused,
    GenerationClosure,
    effective_grid,
    terminal_cutoff,
    validate_closure_evidence,
)
from swing_trading_assistant.strategy.shadow_generation_evidence import (
    FILL_OFF_CALENDAR,
    PLANNING_SESSION_MISSING,
    VALUATION_UNAVAILABLE,
    GenerationReadReport,
    MarketSeries,
    ProgramEvidence,
    build_generation_read,
    cash_factors_from_rates,
    plan_fills,
    program_read,
    session_of,
    total_return_levels,
    uncredited_distributions,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ShadowClosePlanner,
    ShadowClosePlanResult,
)

NEW_YORK = ZoneInfo("America/New_York")


def _weekdays(first: date, count: int) -> tuple[date, ...]:
    days: list[date] = []
    day = first
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return tuple(days)


def _session(day: date) -> GenerationSession:
    return GenerationSession(
        day,
        datetime.combine(day, time(9, 30), NEW_YORK).astimezone(UTC),
        datetime.combine(day, time(16, 0), NEW_YORK).astimezone(UTC),
    )


# A weekday-only provider calendar: five sessions before the frozen window,
# the 1,070 frozen sessions, then five after (neighbours of sessions 1 / 1,070).
PROVIDER = _weekdays(date(2027, 1, 4), 5 + 1070 + 5)
WEEKDAY = GenerationCalendar(tuple(_session(day) for day in PROVIDER[5:1075]))


def _rows(days: Iterable[date], *, early_close: date | None = None) -> bytes:
    return json.dumps([
        {"date": day.isoformat(), "open": "09:30",
         "close": "13:00" if day == early_close else "16:00"}
        for day in days
    ]).encode()


def evidence(
    calendar: GenerationCalendar,
    index: int,
    *,
    provider: tuple[date, ...] = PROVIDER,
    closed: Iterable[date] = (),
    window: int = 7,
    body: bytes | None = None,
    status: int = 200,
    notice: bytes = b"NYSE: markets closed in observance of a national day of mourning.",
    notice_source: str = "https://www.nyse.com/markets/hours-calendars#closure",
    fetched_at: datetime | None = None,
) -> ClosureEvidence:
    """Archived evidence for the closure of frozen session ``index``."""
    day = calendar.session(index).session_date
    start, end = day - timedelta(days=window), day + timedelta(days=window)
    skip = {day, *closed}
    if body is None:
        body = _rows(item for item in provider if start <= item <= end and item not in skip)
    moment = fetched_at or (
        calendar.session(index).open_at - timedelta(hours=12)
    )
    return ClosureEvidence(
        session_date=day,
        calendar_source="alpaca:/v2/calendar",
        calendar_request_start=start,
        calendar_request_end=end,
        calendar_http_status=status,
        calendar_response=body,
        calendar_response_sha256=hashlib.sha256(body).hexdigest(),
        calendar_fetched_at=moment,
        notice_source=notice_source,
        notice_content=notice,
        notice_sha256=hashlib.sha256(notice).hexdigest(),
        notice_fetched_at=moment,
    )


def confirm(
    calendar: GenerationCalendar, index: int, *, recorded_at: datetime | None = None,
    prior: tuple[GenerationClosure, ...] = (), **changes: object,
) -> GenerationClosure:
    item = evidence(calendar, index, closed=(p.session_date for p in prior), **changes)
    moment = recorded_at or calendar.session(index).open_at - timedelta(hours=6)
    return validate_closure_evidence(calendar, item, recorded_at=moment, prior=prior)


def _refused(code: str, calendar: GenerationCalendar, item: ClosureEvidence, *,
             recorded_at: datetime | None = None,
             prior: tuple[GenerationClosure, ...] = ()) -> None:
    moment = recorded_at or item.fetched_at + timedelta(hours=1)
    with pytest.raises(ClosureRefused) as raised:
        validate_closure_evidence(calendar, item, recorded_at=moment, prior=prior)
    assert raised.value.reason_code == code


# --- the evidence record ------------------------------------------------------


@pytest.mark.parametrize("index", [1, 500, 1008, 1070])
def test_affirmative_evidence_confirms_a_closure_at_its_original_index(index: int) -> None:
    closure = confirm(WEEKDAY, index)
    assert closure.session_date == WEEKDAY.session(index).session_date
    assert closure.original_index == index
    item = evidence(WEEKDAY, index)
    assert closure.calendar_response_hash == hashlib.sha256(item.calendar_response).hexdigest()
    assert closure.notice_hash == item.notice_sha256
    assert closure.fetched_at == item.fetched_at
    assert closure.calendar_source == "alpaca:/v2/calendar"
    # Available only once recorded (and fetched): never before.
    assert closure.available_at(closure.recorded_at)
    assert not closure.available_at(closure.recorded_at - timedelta(seconds=1))


def test_failed_empty_or_unparseable_calendar_response_is_not_proof() -> None:
    for item in (
        evidence(WEEKDAY, 500, status=500),
        evidence(WEEKDAY, 500, status=429),
        evidence(WEEKDAY, 500, body=b"[]"),
        evidence(WEEKDAY, 500, body=b"{\"message\": \"rate limited\"}"),
        evidence(WEEKDAY, 500, body=b"<html>gateway timeout</html>"),
        evidence(WEEKDAY, 500, body=b'[{"date": "2029-01-01"}]'),
    ):
        _refused(CLOSURE_CALENDAR_RESPONSE_FAILED, WEEKDAY, item)


def test_truncated_response_or_window_that_misses_a_neighbour_is_incomplete() -> None:
    day = WEEKDAY.session(500).session_date
    before_only = _rows(
        item for item in PROVIDER if day - timedelta(days=7) <= item < day
    )
    _refused(CLOSURE_CALENDAR_RESPONSE_INCOMPLETE, WEEKDAY,
             evidence(WEEKDAY, 500, body=before_only))
    # A frozen session missing from the middle of the response (truncated, or a
    # second closure nobody confirmed) is not proof of this one.
    other = WEEKDAY.session(498).session_date
    _refused(CLOSURE_CALENDAR_RESPONSE_INCOMPLETE, WEEKDAY,
             evidence(WEEKDAY, 500, closed=(other,)))
    # The request window must strictly contain the date.
    item = evidence(WEEKDAY, 500)
    _refused(CLOSURE_CALENDAR_RESPONSE_INCOMPLETE, WEEKDAY,
             replace(item, calendar_request_end=day))


def test_a_date_the_archived_calendar_lists_as_a_session_is_refused() -> None:
    day = WEEKDAY.session(500).session_date
    listed = _rows(item for item in PROVIDER if abs((item - day).days) <= 7)
    _refused(CLOSURE_DATE_IS_SESSION, WEEKDAY, evidence(WEEKDAY, 500, body=listed))


def test_added_session_or_changed_open_close_stays_drift() -> None:
    day = WEEKDAY.session(500).session_date
    window = [item for item in PROVIDER if abs((item - day).days) <= 7 and item != day]
    saturday = next(day + timedelta(days=step) for step in range(1, 8)
                    if (day + timedelta(days=step)).weekday() == 5)
    added = _rows(sorted([*window, saturday]))
    _refused(CLOSURE_CALENDAR_DRIFT, WEEKDAY, evidence(WEEKDAY, 500, body=added))
    early = _rows(window, early_close=window[0])
    _refused(CLOSURE_CALENDAR_DRIFT, WEEKDAY, evidence(WEEKDAY, 500, body=early))


def test_notice_is_required_and_every_source_is_hashed() -> None:
    _refused(CLOSURE_NOTICE_MISSING, WEEKDAY, evidence(WEEKDAY, 500, notice=b""))
    _refused(CLOSURE_NOTICE_MISSING, WEEKDAY, evidence(WEEKDAY, 500, notice_source=" "))
    item = evidence(WEEKDAY, 500)
    _refused(CLOSURE_EVIDENCE_HASH_MISMATCH, WEEKDAY, replace(item, notice_sha256="0" * 64))
    _refused(CLOSURE_EVIDENCE_HASH_MISMATCH, WEEKDAY,
             replace(item, calendar_response_sha256="0" * 64))


def test_only_a_frozen_session_can_be_confirmed_closed() -> None:
    item = evidence(WEEKDAY, 500)
    saturday = next(item.session_date + timedelta(days=step) for step in range(1, 8)
                    if (item.session_date + timedelta(days=step)).weekday() == 5)
    _refused(CLOSURE_NOT_FROZEN_SESSION, WEEKDAY, replace(item, session_date=saturday))


def test_evidence_fetched_after_the_record_or_recorded_after_the_terminal_cutoff() -> None:
    item = evidence(WEEKDAY, 500)
    _refused(CLOSURE_EVIDENCE_AFTER_CUTOFF, WEEKDAY, item,
             recorded_at=item.fetched_at - timedelta(seconds=1))
    late = terminal_cutoff(WEEKDAY) + timedelta(seconds=1)
    _refused(CLOSURE_EVIDENCE_AFTER_CUTOFF, WEEKDAY, evidence(WEEKDAY, 500), recorded_at=late)
    # Exactly at the terminal cutoff is still in time.
    assert terminal_cutoff(WEEKDAY) == read_due_at(WEEKDAY, 1070)
    validate_closure_evidence(WEEKDAY, item, recorded_at=terminal_cutoff(WEEKDAY))


def test_at_most_five_confirmed_closures_a_sixth_is_refused() -> None:
    prior: tuple[GenerationClosure, ...] = ()
    for index in (100, 300, 500, 700, 900):
        prior = (*prior, confirm(WEEKDAY, index, prior=prior))
    assert len(prior) == MAXIMUM_CONFIRMED_CLOSURES
    sixth = evidence(WEEKDAY, 1000, closed=(item.session_date for item in prior))
    _refused(CLOSURE_LIMIT_EXCEEDED, WEEKDAY, sixth, prior=prior)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_record_exchange_closure_is_append_only_bounded_and_point_in_time() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from swing_trading_assistant.strategy.shadow_generation import canonical_json
    from swing_trading_assistant.strategy.shadow_generation_store import (
        load_generation_closures,
        record_exchange_closure,
    )

    engine = create_engine(os.environ["DATABASE_URL"])
    generation_id = uuid.uuid4()
    frozen_at = WEEKDAY.sessions[0].open_at - timedelta(days=1)
    with engine.connect() as connection, connection.begin() as transaction:
        try:
            connection.execute(
                text("""
                    INSERT INTO paper_shadow_generation_manifests
                      (generation_id, strategy_id, lifecycle_version, manifest_hash, manifest,
                       registration_doc_path, registration_doc_hash, b0_documented_hash,
                       b0_active_authority_hash, b0_active_strategy_version,
                       b0_is_research_reference, frozen_calendar_hash, frozen_calendar,
                       start_session, admission_end_session, terminal_session, state,
                       frozen_at, created_at)
                    VALUES (:id, :strategy, 'shadow-generation-v2', :hash, '{}'::jsonb,
                            'docs/24-shadow-generation-1.md', :doc, :b0, :b0, 'v1', false,
                            :cal, CAST(:calendar AS jsonb), :start, :end, :terminal,
                            'FROZEN', :frozen_at, :frozen_at)
                """),
                {
                    "id": generation_id, "strategy": f"w05b-{generation_id.hex[:8]}",
                    "hash": generation_id.hex * 2, "doc": "b" * 64, "b0": "c" * 64,
                    "cal": WEEKDAY.calendar_hash, "calendar": canonical_json(WEEKDAY.as_json()),
                    "start": WEEKDAY.start_session, "end": WEEKDAY.admission_end_session,
                    "terminal": WEEKDAY.terminal_session, "frozen_at": frozen_at,
                },
            )
            session = Session(bind=connection, join_transaction_mode="create_savepoint")
            recorded: list[GenerationClosure] = []
            for index in (100, 300, 500, 700, 900):
                item = evidence(WEEKDAY, index)
                now = item.fetched_at + timedelta(hours=1)
                closure = record_exchange_closure(
                    session, generation_id=generation_id, evidence=item, now=now
                )
                assert closure.original_index == index
                # An identical retry returns the stored record and writes nothing.
                assert record_exchange_closure(
                    session, generation_id=generation_id, evidence=item,
                    now=now + timedelta(hours=1),
                ) == closure
                recorded.append(closure)
            assert load_generation_closures(session, generation_id=generation_id) == tuple(
                recorded
            )
            # Point in time: a read whose cutoff precedes a record does not see it.
            cutoff = recorded[2].recorded_at - timedelta(seconds=1)
            assert load_generation_closures(
                session, generation_id=generation_id, cutoff=cutoff
            ) == tuple(recorded[:2])
            # The same date with other evidence conflicts; a sixth date is refused.
            other = evidence(WEEKDAY, 100, notice=b"another notice")
            for refused, code in (
                (other, CLOSURE_CONFLICT),
                (evidence(WEEKDAY, 1000), CLOSURE_LIMIT_EXCEEDED),
            ):
                with pytest.raises(ClosureRefused) as raised:
                    record_exchange_closure(
                        session, generation_id=generation_id, evidence=refused,
                        now=refused.fetched_at + timedelta(hours=1),
                    )
                assert raised.value.reason_code == code
            count = connection.execute(text(
                "SELECT count(*) FROM paper_shadow_generation_closures "
                "WHERE generation_id = :id"), {"id": generation_id}).scalar_one()
            assert count == 5
            # A closed generation's reads are never repaired by a later record.
            connection.execute(
                text("""
                    INSERT INTO paper_shadow_generation_reads
                      (id, generation_id, manifest_hash, read_kind, session_index, read_session,
                       evidence_cutoff, status, winner, reason_codes, report, report_hash,
                       created_at)
                    VALUES (:id, :generation, :manifest, 'EARLY_STOP', 10, :session, :at,
                            'INCOMPLETE', NULL, '["SHADOW_GENERATION_SAFETY_STOP"]'::jsonb,
                            '{}'::jsonb, :hash, :at)
                """),
                {"id": uuid.uuid4(), "generation": generation_id,
                 "manifest": generation_id.hex * 2, "session": WEEKDAY.session(10).session_date,
                 "at": WEEKDAY.session(10).close_at, "hash": uuid.uuid4().hex * 2},
            )
            late = evidence(WEEKDAY, 950)
            with pytest.raises(ClosureRefused) as raised:
                record_exchange_closure(
                    session, generation_id=generation_id, evidence=late,
                    now=late.fetched_at + timedelta(hours=1),
                )
            assert raised.value.reason_code == CLOSURE_GENERATION_CLOSED
        finally:
            transaction.rollback()
    engine.dispose()


# --- planning, admission and activation by ORIGINAL index (step 2) ------------


def _closed(*indexes: int, calendar: GenerationCalendar = WEEKDAY) -> frozenset[date]:
    return frozenset(calendar.session(index).session_date for index in indexes)


def test_admission_stays_original_index_1_to_1008_and_a_closed_1008_is_not_made_up() -> None:
    closed = _closed(1008)
    assert admission_open(WEEKDAY, WEEKDAY.session(1007).session_date, closed)
    # Session 1,008 is exempt (no plan expected); 1,009 never becomes a makeup.
    assert not admission_open(WEEKDAY, WEEKDAY.session(1008).session_date, closed)
    assert not admission_open(WEEKDAY, WEEKDAY.session(1009).session_date, closed)
    # Without a closure the window is exactly W-05's.
    assert admission_open(WEEKDAY, WEEKDAY.session(1008).session_date)
    assert not admission_open(WEEKDAY, WEEKDAY.session(1009).session_date)


@pytest.mark.parametrize(("signal", "closure"), [(499, 500), (499, 501), (1007, 1008)])
def test_a_confirmed_closure_consumes_no_activation_session(signal: int, closure: int) -> None:
    closed = _closed(closure)
    actual = actual_sessions_after(WEEKDAY, signal, 2, closed)
    assert closure not in {WEEKDAY.index_of(item.session_date) for item in actual}
    assert len(actual) == 2
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(signal), activation=actual, closed=closed
    ) == ()
    # The frozen (closed) date offered as an activation session is drift.
    frozen = (WEEKDAY.session(signal + 1), WEEKDAY.session(signal + 2))
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(signal), activation=frozen, closed=closed
    ) == (CALENDAR_DRIFT,)
    # Unknown status (no confirmed record): the skipped session stays drift.
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(signal), activation=actual
    ) == (CALENDAR_DRIFT,)


def test_added_session_or_changed_open_close_remains_drift_with_closures() -> None:
    closed = _closed(500)
    actual = actual_sessions_after(WEEKDAY, 499, 2, closed)
    moved = (replace(actual[0], close_at=actual[0].close_at - timedelta(hours=3)), actual[1])
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(499), activation=moved, closed=closed
    ) == (CALENDAR_DRIFT,)
    saturday = next(
        WEEKDAY.session(499).session_date + timedelta(days=step) for step in range(1, 8)
        if (WEEKDAY.session(499).session_date + timedelta(days=step)).weekday() == 5
    )
    added = (_session(saturday), actual[0])
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(499), activation=added, closed=closed
    ) == (CALENDAR_DRIFT,)
    # A closed date can never be a signal session.
    assert planning_calendar_reasons(
        WEEKDAY, signal=WEEKDAY.session(500), activation=actual, closed=closed
    ) == (CALENDAR_DRIFT,)


class _ClosureRepository(_GenerationRepository):
    def __init__(self, programs: tuple[FrozenShadowProgram, ...],
                 calendar: GenerationCalendar, closed: frozenset[date]) -> None:
        super().__init__(programs, calendar)
        self.closed = closed
        self.asked: list[datetime] = []

    def generation_closed_sessions(self, generation_id: uuid.UUID, *, as_of: datetime) -> (
        frozenset[date]
    ):
        assert generation_id == GENERATION_ID
        self.asked.append(as_of)
        return self.closed


def _closure_inputs(signal_index: int, closure_index: int, program: FrozenShadowProgram):
    """Planner inputs whose provider activation sessions skip the closed date."""
    inputs = _inputs(signal_index, program)
    position = 250 + signal_index
    following = [item for item in LIFECYCLE_DAYS[position + 1 : position + 4]
                 if item.session_date != CALENDAR.session(closure_index).session_date]
    return replace(inputs, activation_sessions=(following[0], following[1]))


@pytest.mark.parametrize(("signal", "closure"), [(499, 500), (1007, 1008)])
def test_planner_skips_a_confirmed_closure_and_plans_on_the_next_actual_sessions(
    signal: int, closure: int,
) -> None:
    program = generation_program("V3")
    closed = frozenset({CALENDAR.session(closure).session_date})
    repository = _ClosureRepository((program,), CALENDAR, closed)
    inputs = _closure_inputs(signal, closure, program)
    with pytest.raises(_Reached):
        ShadowClosePlanner(repository).run(inputs)
    assert repository.ledgers == [(program.id, ShadowCohort.CHALLENGER)]
    assert repository.asked == [inputs.now]
    # Unknown status: the same provider calendar without a confirmed record
    # fails closed (no ledger read), as does a repository without closures.
    for unknown in (_ClosureRepository((program,), CALENDAR, frozenset()),
                    _GenerationRepository((program,), CALENDAR)):
        assert ShadowClosePlanner(unknown).run(inputs).status == "FAILED_CLOSED"
        assert unknown.ledgers == []


def test_planner_never_plans_a_confirmed_closed_date() -> None:
    program = generation_program("V1")
    closed = frozenset({CALENDAR.session(500).session_date})
    repository = _ClosureRepository((program,), CALENDAR, closed)
    result = ShadowClosePlanner(repository).run(_inputs(500, program))
    assert result == ShadowClosePlanResult(status="IDLE")
    assert repository.ledgers == []


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_hold_and_close_clocks_count_actual_sessions_only() -> None:
    """market_sessions is upsert-only, so a stale row stays for a closed date; a
    confirmed closure recorded by the cutoff consumes no hold session and is no
    expected close; before it is recorded the clocks are W-05's (point in time)."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from test_shadow_conditional_postgres import _bar, _insert
    from test_shadow_generation_manifest import _far_calendar, registration

    from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
    from swing_trading_assistant.strategy.shadow_generation_manifest import B0_PARAMETERS
    from swing_trading_assistant.strategy.shadow_generation_store import record_exchange_closure
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
        _conditional_close_evidence,
        _holding_session,
        _trailing_close_coverage,
    )

    calendar = _far_calendar()
    now = calendar.sessions[0].open_at - timedelta(hours=10)
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        try:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            version_id = uuid.uuid4()
            connection.execute(text(
                "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
                "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
                "'ACTIVE', :at)"
            ), {"id": version_id, "sid": STRATEGY_ID, "version": f"w05b-{version_id.hex[:12]}",
                "hash": B0_PARAMETERS.parameter_hash, "code": "a" * 64, "at": now})
            connection.execute(text(
                "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
                "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
                "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
                "NULL, 'BASELINE', '[\"W05B_TEST\"]'::jsonb, :key, true, false, :at)"
            ), {"id": uuid.uuid4(), "version_id": version_id, "key": f"w05b:{version_id}",
                "at": now - timedelta(minutes=1)})
            for item in calendar.sessions[:20]:
                connection.execute(text(
                    "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
                    "calendar_version, ingested_at) VALUES (:day, :open, :close, 'alpaca', "
                    "'alpaca-v2', :at) ON CONFLICT (session_date) DO NOTHING"
                ), {"day": item.session_date, "open": item.open_at, "close": item.close_at,
                    "at": now})
            manifest = PostgresShadowChallengerRepository(factory).register_generation(
                registration(calendar), now=now
            )
            program = next(item for item in manifest.programs if item.cohort_label == "V3")
            instrument = uuid.uuid4()
            evaluation_id, plan_id = uuid.uuid4(), uuid.uuid4()
            digest = "a" * 64
            # Minimal evaluation, plan and bar rows (constraint triggers off for
            # this setup only): the clocks need the plan -> program link and bars.
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            _insert(connection, "paper_shadow_challenger_evaluations", id=evaluation_id,
                    program_id=program.id, cohort="CHALLENGER", instrument_id=instrument,
                    symbol="XYZ", signal_session=calendar.session(3).session_date,
                    parameter_hash=program.challenger_parameter_hash, input_hash=digest,
                    decision_hash=digest, status="ACCEPTED", decision_snapshot={},
                    source_bar_hashes=[], universe_release_hash=program.universe_release_hash,
                    market_calendar_hash=program.market_calendar_hash,
                    paper_authority=False, live_authority=False, created_at=now)
            _insert(connection, "paper_shadow_challenger_plans", id=plan_id,
                    program_id=program.id, cohort="CHALLENGER", symbol="XYZ",
                    signal_session=calendar.session(3).session_date,
                    strategy_version="shadow", parameter_hash=program.challenger_parameter_hash,
                    plan_decision_hash=digest, source_evaluation_id=evaluation_id,
                    source_evaluation_hash=digest,
                    universe_release_hash=program.universe_release_hash,
                    market_calendar_hash=program.market_calendar_hash,
                    planning_policy_hash=program.planning_policy_hash,
                    portfolio_policy_evidence={}, selection_rank=1, plan_snapshot={},
                    valid_from=calendar.session(4).open_at,
                    expires_at=calendar.session(5).close_at,
                    paper_authority=False, live_authority=False, created_at=now)
            for index in range(1, 16):
                if index != 10:  # no bar exists for the closed date
                    item = calendar.session(index)
                    _bar(connection, instrument, item.session_date, item.close_at,
                         Decimal(100 + index), item.close_at + timedelta(minutes=10))
            connection.execute(text("SET LOCAL session_replication_role = origin"))
            entry, current = calendar.session(5), calendar.session(15)
            # Recorded late (after session 15's close): a cutoff before the record
            # still sees W-05's clocks; one after it sees actual sessions only.
            closure_evidence = evidence(calendar, 10, provider=calendar.dates, window=3)
            recorded_at = current.close_at + timedelta(hours=1)
            with factory.begin() as session:
                record_exchange_closure(session, generation_id=manifest.generation_id,
                                        evidence=closure_evidence, now=recorded_at)
            known = current.close_at + timedelta(hours=2)
            before = current.close_at + timedelta(minutes=30)
            with factory() as session:
                assert _holding_session(
                    session, plan_id=plan_id, entry_session=entry.session_date,
                    current_session=current.session_date, evidence_cutoff_at=known,
                ) == 10
                assert _holding_session(
                    session, plan_id=plan_id, entry_session=entry.session_date,
                    current_session=current.session_date, evidence_cutoff_at=before,
                ) == 11
                coverage = _trailing_close_coverage(
                    session, plan_id=plan_id, entry_session=entry.session_date,
                    current_session=current.session_date, evidence_cutoff_at=known,
                )
                assert coverage["complete_close_through_at"] == current.close_at
                assert coverage["complete_close_expected_at"] == current.close_at
                evidence_rows = _conditional_close_evidence(
                    session, plan_id=plan_id, market_session=current.session_date,
                    evidence_cutoff_at=known,
                )
                assert evidence_rows["completed_closes"] == tuple(
                    Decimal(100 + index) for index in (8, 9, 11, 12, 13, 14)
                )
                # Unknown at the cutoff: the stale row is still an expected close
                # without a bar, so coverage stops before it and no six closes.
                stale = _trailing_close_coverage(
                    session, plan_id=plan_id, entry_session=entry.session_date,
                    current_session=current.session_date, evidence_cutoff_at=before,
                )
                assert stale["complete_close_through_at"] == calendar.session(9).close_at
                assert stale["complete_close_expected_at"] == current.close_at
                assert "completed_closes" not in _conditional_close_evidence(
                    session, plan_id=plan_id, market_session=current.session_date,
                    evidence_cutoff_at=before,
                )
        finally:
            transaction.rollback()
    engine.dispose()


# --- the actual-session evidence grid (step 3) -------------------------------
#
# The read fixtures reuse W-05's synthetic full-horizon evidence
# (test_shadow_generation_reads): 300 closed trades per program on the
# consecutive-day CALENDAR, entries at frozen index 4 + 3n, exits at 6 + 3n, so
# an index = 2 (mod 3) up to 903 is a session a position is held over (no fill).


def closure(index: int, *, recorded_at: datetime | None = None,
            calendar: GenerationCalendar = CALENDAR) -> GenerationClosure:
    """A confirmed closure of frozen ``index`` recorded before its session opens."""
    moment = recorded_at or calendar.session(index).open_at - timedelta(hours=6)
    return GenerationClosure(
        session_date=calendar.session(index).session_date,
        original_index=index,
        calendar_response_hash="c" * 64,
        notice_hash="d" * 64,
        fetched_at=moment - timedelta(hours=1),
        calendar_source="alpaca:/v2/calendar",
        notice_source="https://www.nyse.com/markets/hours-calendars#closure",
        recorded_at=moment,
    )


def _without(market: MarketSeries, days: Iterable[date]) -> MarketSeries:
    """No QQQ level and no cash factor on dates the exchange did not trade."""
    gone = set(days)
    return replace(
        market,
        qqq_levels={day: value for day, value in market.qqq_levels.items() if day not in gone},
        cash_factors={day: value for day, value in market.cash_factors.items()
                      if day not in gone},
    )


def _closed_programs(indexes: Iterable[int], **overrides: ProgramEvidence) -> (
    dict[str, ProgramEvidence]
):
    """W-05's complete family with no planning run and no mark on closed dates."""
    days = {CALENDAR.session(index).session_date for index in indexes}
    programs = _complete_programs(**overrides)
    return {
        label: replace(
            evidence_item,
            planned_sessions=evidence_item.planned_sessions - days,
            marks={key: value for key, value in evidence_item.marks.items()
                   if key[1] not in days},
        )
        for label, evidence_item in programs.items()
    }


def _read(kind: str, index: int, programs: dict[str, ProgramEvidence], *,
          closures: tuple[GenerationClosure, ...] = (), market: MarketSeries | None = None,
          family: object = None) -> GenerationReadReport:
    closed = [item.session_date for item in closures]
    return build_generation_read(
        kind=kind, session_index=index, calendar=CALENDAR, programs=programs,
        market=market or _without(_market(), closed),
        family_assessor=family or (_Family() if kind == TERMINAL else _never),
        closures=closures,
    )


def _grid(*indexes: int, upto: int = 1070) -> tuple[date, ...]:
    days = {CALENDAR.session(index).session_date for index in indexes}
    return tuple(day for day in CALENDAR.prefix(upto) if day not in days)


@pytest.mark.parametrize("index", [1, 500, 950])
def test_one_closure_is_exempt_and_the_grid_is_shared_by_every_program_and_qqq(
    index: int,
) -> None:
    family = _Family()
    closures = (closure(index),)
    read = _read(TERMINAL, 1070, _closed_programs((index,)), closures=closures, family=family)
    grid = _grid(index)
    assert read.status == "ELIGIBLE" and read.winner == "V1"
    # One family call over the actual-session grid (21/63 ACTUAL-session blocks).
    assert family.calls[0][0] == grid and len(grid) == 1069
    assert set(family.calls[0][1]) == set(grid)
    report = read.report
    assert report["original_calendar_hash"] == CALENDAR.calendar_hash
    assert report["calendar_hash"] == canonical_hash(list(CALENDAR.prefix(1070)))
    assert report["effective_calendar_hash"] == canonical_hash(list(grid))
    assert report["original_sessions"] == 1070
    assert report["actual_sessions"] == 1069 and report["actual_returns"] == 1068
    assert report["closures"] == [closures[0].as_json()]
    assert report["valuation_session"] == grid[-1]
    for label in ("B0", "V1", "V2", "V3"):
        assert report["programs"][label]["data_complete"] is True
        program = program_read(
            _closed_programs((index,))[label], label=label, calendar=CALENDAR,
            session_index=1070, market=_without(_market(), _grid_days(index)), terminal=True,
            grid=effective_grid(CALENDAR, 1070, closures, cutoff=read_due_at(CALENDAR, 1070)),
        )
        assert program.inputs is not None and program.inputs.calendar == grid
        # Every curve starts on the first retained session (W-06 initialisation).
        assert next(iter(program.curve)) == grid[0]


def _grid_days(*indexes: int) -> list[date]:
    return [CALENDAR.session(index).session_date for index in indexes]


def test_closure_on_the_first_session_initialises_every_curve_on_session_2() -> None:
    read = _read(TERMINAL, 1070, _closed_programs((1,)), closures=(closure(1),))
    assert read.status == "ELIGIBLE"
    qqq = core_satellite.qqq_comparator_curve(
        _grid(1), _market().qqq_levels, GENERATION_INITIAL_EQUITY
    )
    assert next(iter(qqq.curve)) == CALENDAR.session(2).session_date
    assert read.report["qqq_comparator"]["curve_hash"] == canonical_hash(
        sorted(qqq.curve.items())
    )


def test_unconfirmed_missing_day_is_not_exempted_planning_bars_or_qqq() -> None:
    """Missing bars, a missing QQQ level or a missing planning run without a
    confirmed closure record are unknown status: INCOMPLETE, never exempted."""
    day = CALENDAR.session(500).session_date
    read = _read(TERMINAL, 1070, _closed_programs((500,)), family=_never,
                 market=_without(_market(), [day]))
    assert read.status == "INCOMPLETE" and read.winner is None
    reasons = read.report["programs"]["V1"]["reasons"]
    assert PLANNING_SESSION_MISSING in reasons and VALUATION_UNAVAILABLE in reasons
    assert read.report["closures"] == [] and read.report["actual_sessions"] == 1070
    # A single-symbol halt (one program's mark missing on an open day) is not a
    # closure either, even with another date confirmed closed.
    halted = _closed_programs((500,))
    v2 = halted["V2"]
    instrument = next(iter(v2.marks))[0]
    halted["V2"] = replace(v2, marks={
        key: value for key, value in v2.marks.items()
        if key != (instrument, CALENDAR.session(599).session_date)
    })
    read = _read(TERMINAL, 1070, halted, closures=(closure(500),), family=_never)
    assert read.status == "INCOMPLETE"
    assert VALUATION_UNAVAILABLE in read.report["programs"]["V2"]["reasons"]


def test_closure_on_the_terminal_session_values_at_the_last_actual_session() -> None:
    family = _Family()
    read = _read(TERMINAL, 1070, _closed_programs((1070,)), closures=(closure(1070),),
                 family=family)
    last = CALENDAR.session(1069).session_date
    assert read.status == "ELIGIBLE"
    assert family.calls[0][0][-1] == last
    assert read.report["valuation_session"] == last
    assert read.report["session_index"] == 1070  # the read keeps its ORIGINAL index
    terminal = read.report["programs"]["V1"]["terminal_wealth"]
    assert terminal is not None
    # No invented terminal-date mark or return: nothing is valued on 1,070.
    assert all(CALENDAR.session(1070).session_date not in day_set
               for day_set in (set(family.calls[0][0]), set(family.calls[0][1])))
    # The cutoff is unchanged: the frozen 1,070 close + 12 h.
    assert read_due_at(CALENDAR, 1070) == CALENDAR.session(1070).close_at + READ_EVIDENCE_DELAY


def test_original_index_1008_closed_needs_no_planning_run_and_admits_nothing_later() -> None:
    read = _read(TERMINAL, 1070, _closed_programs((1008,)), closures=(closure(1008),))
    assert read.status == "ELIGIBLE"
    assert all(read.report["programs"][label]["data_complete"]
               for label in ("B0", "V1", "V2", "V3"))
    assert not admission_open(CALENDAR, CALENDAR.session(1009).session_date,
                              {CALENDAR.session(1008).session_date})


def test_closure_in_the_last_62_indexes_never_extends_the_tail() -> None:
    """A plan admitted on 1,008 and still open at 1,070 stays unresolved: a
    closure at 1,040 consumes no hold day, but the fixed tail is not extended,
    no fill is forced and the whole family is terminal INCOMPLETE."""
    programs = _closed_programs((1040,), V2=_evidence("V2", open_last=True))
    read = _read(TERMINAL, 1070, programs, closures=(closure(1040),), family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None
    assert read.decision is not None
    assert V3_UNRESOLVED_OUTCOMES in read.decision.reasons["V2"]
    assert read.report["session_index"] == 1070
    assert read.report["valuation_session"] == CALENDAR.session(1070).session_date
    assert read.report["actual_sessions"] == 1069


FIVE = (101, 302, 500, 701, 950)


def test_five_closures_complete_a_sixth_makes_the_terminal_read_incomplete() -> None:
    closures = tuple(closure(index) for index in FIVE)
    read = _read(TERMINAL, 1070, _closed_programs(FIVE), closures=closures)
    assert read.status == "ELIGIBLE" and read.report["actual_sessions"] == 1065
    assert len(read.report["closures"]) == 5
    # A sixth confirmed record (the store refuses it; checked here regardless).
    six = (*closures, closure(980))
    read = _read(TERMINAL, 1070, _closed_programs((*FIVE, 980)), closures=six, family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None
    assert read.report["closure_limit_exceeded"] is True
    for label in ("B0", "V1", "V2", "V3"):
        assert CLOSURE_LIMIT_EXCEEDED in read.report["programs"][label]["reasons"]
    # The usual case: the sixth was refused, so its date is unexempted (no
    # planning run, no bars, no QQQ level) and the read is INCOMPLETE.
    read = _read(TERMINAL, 1070, _closed_programs((*FIVE, 980)), closures=closures,
                 market=_without(_market(), _grid_days(*FIVE, 980)), family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None


def test_closure_evidence_after_a_read_cutoff_is_not_used_by_that_read() -> None:
    cutoff_126 = read_due_at(CALENDAR, 126)
    late = closure(101, recorded_at=cutoff_126 + timedelta(seconds=1))
    on_time = closure(101, recorded_at=cutoff_126)
    programs = _closed_programs((101,))
    market = _without(_market(), _grid_days(101))
    stale = _read(DESCRIPTIVE, 126, programs, closures=(late,), market=market)
    assert stale.report["closures"] == []
    assert PLANNING_SESSION_MISSING in stale.report["programs"]["V1"]["reasons"]
    # Exactly at the cutoff it is known; a later read uses the late record.
    exact = _read(DESCRIPTIVE, 126, programs, closures=(on_time,), market=market)
    assert exact.report["programs"]["V1"]["data_complete"] is True
    later = _read(DESCRIPTIVE, 252, programs, closures=(late,), market=market)
    assert later.report["programs"]["V1"]["data_complete"] is True
    assert later.report["closures"] == [late.as_json()]
    # Evidence fetched after the cutoff (even if recorded "before") is unknown.
    fetched_late = replace(on_time, fetched_at=cutoff_126 + timedelta(minutes=1))
    assert not fetched_late.available_at(cutoff_126)
    # A closure after the read session does not change that read's grid.
    future = _read(DESCRIPTIVE, 126, _complete_programs(), closures=(closure(200),))
    assert future.report["closures"] == [] and future.report["actual_sessions"] == 126


def test_a_fill_inside_a_closed_session_is_off_calendar() -> None:
    program = PROGRAMS["V1"]
    plan = _trade(program, uuid.uuid4(), 1, entry_index=500, exit_index=502,
                  exit_price=Decimal("101"))
    closed = frozenset(_grid_days(500))
    fills, reasons = plan_fills(plan, CALENDAR, closed)
    assert FILL_OFF_CALENDAR in reasons and fills == ()
    # After a closed session's frozen close it belongs to the last actual session.
    after = CALENDAR.session(500).close_at + timedelta(hours=1)
    assert session_of(CALENDAR, after, closed) == CALENDAR.session(499).session_date
    assert session_of(CALENDAR, after) == CALENDAR.session(500).session_date


# --- income across a closure: distributions and DTB3 accrual ------------------


def test_distribution_on_a_closed_ex_date_is_credited_at_the_next_actual_close() -> None:
    days = CALENDAR.prefix(3)
    grid = (days[0], days[2])  # day 1 closed
    closes = {days[0]: Decimal("100"), days[2]: Decimal("99")}
    levels = total_return_levels(grid, closes, {days[1]: Decimal("1")})
    assert levels[days[2]] == Decimal("100") * (Decimal("99") + 1) / Decimal("100")
    assert days[1] not in levels  # no phantom level on the closed date
    # Nothing falls outside the grid here; on a closed read session it would be
    # reported (not dropped).
    assert uncredited_distributions(days, grid, {days[1]: Decimal("1")}) == ()
    terminal_closed = (days[0], days[1])
    assert uncredited_distributions(days, terminal_closed, {days[2]: Decimal("1")}) == (
        (days[2], Decimal("1")),
    )


def test_dtb3_factor_spans_the_whole_calendar_day_gap() -> None:
    rate = Decimal("4.5")
    friday = next(day for day in WEEKDAY.dates[10:] if day.weekday() == 4)
    index = WEEKDAY.index_of(friday)
    assert index is not None
    monday = WEEKDAY.session(index + 1).session_date
    tuesday = WEEKDAY.session(index + 2).session_date
    grid = (friday, tuesday)  # Monday confirmed closed
    factors = cash_factors_from_rates(grid, {friday - timedelta(days=1): rate})
    assert factors[tuesday] == 1 + rate / 100 * Decimal(4) / 365
    assert (tuesday - friday).days == 4 and monday not in factors
    # Over a whole read, the grid accrues every calendar day of the window.
    closed = {WEEKDAY.session(item).session_date for item in (101, 302, 500)}
    window = WEEKDAY.prefix(600)
    effective = tuple(day for day in window if day not in closed)
    accrued = sum(
        (later - earlier).days for earlier, later in zip(effective, effective[1:], strict=False)
    )
    assert accrued == (window[-1] - window[0]).days
    full = cash_factors_from_rates(effective, {window[0] - timedelta(days=5): rate})
    for earlier, later in zip(effective, effective[1:], strict=False):
        assert full[later] == 1 + rate / 100 * Decimal((later - earlier).days) / 365


def test_family_statistic_counts_actual_sessions_with_the_unchanged_n03_gates() -> None:
    """The real family assessor (252/21/63, seed, resamples, Holm unchanged)
    sees 1,067 returns between adjacent retained sessions, not 1,069."""
    closures = (closure(500), closure(950))
    read = _read(TERMINAL, 1070, _closed_programs((500, 950)), closures=closures,
                 family=es.assess_family)
    assert read.decision is not None and read.decision.family is not None
    assert read.decision.family.observations == 1067
    assert read.report["actual_returns"] == 1067
    primary = read.decision.family.primary
    assert primary is not None and primary.block_length == 21
    assert read.decision.family.sensitivity is not None
    assert read.decision.family.sensitivity.block_length == 63


def test_without_closures_the_read_is_exactly_w05s() -> None:
    family = _Family()
    read = _read(TERMINAL, 1070, _complete_programs(), family=family)
    assert family.calls[0][0] == DATES
    assert read.report["effective_calendar_hash"] == read.report["calendar_hash"]
    assert read.report["closures"] == [] and read.report["closure_limit_exceeded"] is False
    assert read.report["schema_version"] == "shadow-generation-read-v2"


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_reads_use_closures_known_at_each_fixed_cutoff() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from test_shadow_generation_manifest import _far_calendar, registration

    from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
    from swing_trading_assistant.strategy.shadow_generation_manifest import B0_PARAMETERS
    from swing_trading_assistant.strategy.shadow_generation_reads import (
        PostgresShadowGenerationReadRunner,
    )
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )

    calendar = _far_calendar()
    now = calendar.sessions[0].open_at - timedelta(hours=10)

    class _Market:
        def __init__(self) -> None:
            self.seen: list[tuple[int, frozenset[date]]] = []

        def series(self, session: object, *, dates: tuple[date, ...], cutoff: datetime,
                   closed: frozenset[date] = frozenset()) -> MarketSeries:
            self.seen.append((len(dates), closed))
            return _market(dates=tuple(day for day in dates if day not in closed))

    market = _Market()
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        try:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            version_id = uuid.uuid4()
            connection.execute(text(
                "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
                "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
                "'ACTIVE', :at)"
            ), {"id": version_id, "sid": STRATEGY_ID, "version": f"w05b-{version_id.hex[:12]}",
                "hash": B0_PARAMETERS.parameter_hash, "code": "a" * 64, "at": now})
            connection.execute(text(
                "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
                "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
                "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
                "NULL, 'BASELINE', '[\"W05B_TEST\"]'::jsonb, :key, true, false, :at)"
            ), {"id": uuid.uuid4(), "version_id": version_id, "key": f"w05b:{version_id}",
                "at": now - timedelta(minutes=1)})
            for item in calendar.sessions[:5]:
                connection.execute(text(
                    "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
                    "calendar_version, ingested_at) VALUES (:day, :open, :close, 'alpaca', "
                    "'alpaca-v2', :at) ON CONFLICT (session_date) DO NOTHING"
                ), {"day": item.session_date, "open": item.open_at, "close": item.close_at,
                    "at": now})
            repository = PostgresShadowChallengerRepository(factory)
            manifest = repository.register_generation(registration(calendar), now=now)
            early = evidence(calendar, 50, provider=calendar.dates, window=3)
            first = repository.record_exchange_closure(
                manifest.generation_id, early, now=early.fetched_at + timedelta(hours=1)
            )
            # Recorded after read 126's cutoff: read 126 does not use it, 252 does.
            late = evidence(calendar, 100, provider=calendar.dates, window=3)
            cutoff_126 = read_due_at(calendar, 126)
            second = repository.record_exchange_closure(
                manifest.generation_id, late, now=cutoff_126 + timedelta(hours=1)
            )
            assert repository.generation_closed_sessions(
                manifest.generation_id, as_of=cutoff_126
            ) == {first.session_date}
            runner = PostgresShadowGenerationReadRunner(factory, market=market)
            assert runner.run(now=read_due_at(calendar, 252)) == 2
            reports = dict(connection.execute(text(
                "SELECT session_index, report FROM paper_shadow_generation_reads "
                "WHERE generation_id=:id ORDER BY session_index"),
                {"id": manifest.generation_id}).all())
            assert [item["session_date"] for item in reports[126]["closures"]] == [
                first.session_date.isoformat()
            ]
            assert reports[126]["actual_sessions"] == 125
            assert [item["session_date"] for item in reports[252]["closures"]] == [
                first.session_date.isoformat(), second.session_date.isoformat()
            ]
            assert reports[252]["actual_sessions"] == 250
            assert reports[252]["original_calendar_hash"] == calendar.calendar_hash
            # The market source sees the ORIGINAL window plus the exempt dates.
            assert market.seen == [
                (126, frozenset({first.session_date})),
                (252, frozenset({first.session_date, second.session_date})),
            ]
            cutoffs = [row[0] for row in connection.execute(text(
                "SELECT evidence_cutoff FROM paper_shadow_generation_reads "
                "WHERE generation_id=:id ORDER BY session_index"),
                {"id": manifest.generation_id}).all()]
            assert cutoffs == [read_due_at(calendar, 126), read_due_at(calendar, 252)]
        finally:
            transaction.rollback()
    engine.dispose()
