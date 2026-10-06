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

from swing_trading_assistant.strategy.shadow_challenger import FrozenShadowProgram, ShadowCohort
from swing_trading_assistant.strategy.shadow_generation import (
    CALENDAR_DRIFT,
    GenerationCalendar,
    GenerationSession,
    actual_sessions_after,
    admission_open,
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
    terminal_cutoff,
    validate_closure_evidence,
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
    from decimal import Decimal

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
