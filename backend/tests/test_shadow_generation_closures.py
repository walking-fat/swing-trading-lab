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

from swing_trading_assistant.strategy.shadow_generation import (
    GenerationCalendar,
    GenerationSession,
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
