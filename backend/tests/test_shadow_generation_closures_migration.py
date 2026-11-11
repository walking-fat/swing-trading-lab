"""0046: confirmed full-exchange closures of a frozen Shadow generation (W-05b; N-09)."""

from __future__ import annotations

import io
import os
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0046_generation_closures"
PREVIOUS = "0045_benchmark_dividends"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0046_follows_0045_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-17's 0047_signal_loss_sessions follows 0046 (W-19's 0048 is the head).
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0046_keeps_the_n09_bounds_as_constraints_and_touches_no_row() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "CREATE TABLE paper_shadow_generation_closures",
        "closure_ordinal BETWEEN 1 AND 5",
        "UNIQUE (generation_id, closure_ordinal)",
        "UNIQUE (generation_id, session_date)",
        "original_index BETWEEN 1 AND 1070",
        "calendar_http_status = 200",
        "calendar_request_start < session_date",
        "session_date < calendar_request_end",
        "calendar_fetched_at <= recorded_at AND notice_fetched_at <= recorded_at",
        "paper_shadow_generation_closures_append_only",
        "paper_shadow_generation_closures_no_truncate",
    ):
        assert fragment in sql, fragment
    for forbidden in ("UPDATE paper_", "INSERT INTO paper_", "ALTER TABLE", "frozen_calendar"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0046 downgrade refused" in downgrade


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0046_at_most_five_closures_append_only_in_postgres() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    generation_id = uuid.uuid4()
    start = date(2031, 1, 6)
    calendar = [(start + timedelta(days=index)).isoformat() for index in range(1070)]
    now = datetime(2031, 1, 1, tzinfo=UTC)
    with engine.connect() as connection:
        transaction = connection.begin()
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
                    VALUES (:id, 'champion_v1', 'shadow-generation-v2', :hash, '{}'::jsonb,
                            'docs/24-shadow-generation-1.md', :doc, :b0, :b0, 'v1', false,
                            :cal, CAST(:calendar AS jsonb), :start, :end, :terminal,
                            'FROZEN', :now, :now)
                """),
                {
                    "id": generation_id, "hash": uuid.uuid4().hex * 2, "doc": "b" * 64,
                    "b0": "c" * 64, "cal": "d" * 64,
                    "calendar": str(calendar).replace("'", '"'),
                    "start": start, "end": date.fromisoformat(calendar[1007]),
                    "terminal": date.fromisoformat(calendar[-1]), "now": now,
                },
            )
            insert = text("""
                INSERT INTO paper_shadow_generation_closures
                  (id, generation_id, closure_ordinal, session_date, original_index,
                   calendar_source, calendar_request_start, calendar_request_end,
                   calendar_http_status, calendar_response, calendar_response_sha256,
                   calendar_fetched_at, notice_source, notice_content, notice_sha256,
                   notice_fetched_at, recorded_at, record_hash)
                VALUES (:id, :generation, :ordinal, :day, :index, 'alpaca:/v2/calendar',
                        :before, :after, :status, :body, :digest, :now, 'nyse:notice',
                        :notice, :digest, :now, :recorded, :record)
            """)

            def row(ordinal: int, day: date | None = None, **changes: object) -> (
                dict[str, object]
            ):
                day = day or start + timedelta(days=10 * ordinal)
                return {
                    "id": uuid.uuid4(), "generation": generation_id, "ordinal": ordinal,
                    "day": day, "index": 1 + 10 * ordinal,
                    "before": day - timedelta(days=3), "after": day + timedelta(days=3),
                    "status": 200, "body": b'[{"date":"x"}]', "digest": "e" * 64,
                    "notice": b"closed", "now": now, "recorded": now,
                    "record": uuid.uuid4().hex * 2, **changes,
                }

            def refused(values: dict[str, object]) -> None:
                nested = connection.begin_nested()
                with pytest.raises(DBAPIError):
                    connection.execute(insert, values)
                nested.rollback()

            for ordinal in range(1, 5):
                connection.execute(insert, row(ordinal))
            refused({**row(5), "ordinal": 2})  # an ordinal is used once
            refused(row(5, day=start + timedelta(days=10)))  # a date is recorded once
            refused(row(5, status=500))  # a failed calendar read is no evidence
            refused(row(5, before=start + timedelta(days=50)))  # window must contain the date
            refused(row(5, recorded=now - timedelta(seconds=1)))  # evidence after the record
            refused(row(5, index=0))  # only frozen indexes 1..1,070
            connection.execute(insert, row(5))
            refused(row(6))  # a sixth closure cannot be stored
            for statement in (
                "UPDATE paper_shadow_generation_closures SET original_index = 2",
                "DELETE FROM paper_shadow_generation_closures",
                "TRUNCATE paper_shadow_generation_closures",
            ):
                nested = connection.begin_nested()
                with pytest.raises(DBAPIError):
                    connection.execute(text(statement))
                nested.rollback()
        finally:
            transaction.rollback()
    engine.dispose()
