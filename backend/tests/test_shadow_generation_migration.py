"""0044: long frozen Shadow generation lifecycle (W-05; N-01, N-02)."""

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

REVISION = "0044_shadow_generation"
PREVIOUS = "0043_sector_classification"


def _offline_upgrade() -> str:
    output = io.StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), f"{PREVIOUS}:{REVISION}", sql=True)
    return output.getvalue()


def test_0044_follows_0043_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-01a's 0045_benchmark_dividends follows 0044 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0044_labels_existing_programs_legacy_without_rewriting_them() -> None:
    sql = _offline_upgrade()
    # Existing rows get the legacy label by default; nothing is updated.
    assert "DEFAULT 'prospective-shadow-v1'" in sql
    assert "UPDATE paper_shadow_challenger_programs" not in sql
    assert "INSERT INTO paper_shadow_challenger" not in sql
    # Frozen values of the long lifecycle are schema constants.
    for fragment in (
        "admission_sessions = 1008",
        "maturation_sessions = 62",
        "terminal_session_index = 1070",
        "'[126, 252, 504, 756]'::jsonb",
        "jsonb_array_length(frozen_calendar) = 1070",
        "b0_is_research_reference = (b0_documented_hash <> b0_active_authority_hash)",
        "uq_shadow_generation_closing_read",
        "paper_shadow_generation_manifests_append_only",
        "paper_shadow_generation_reads_append_only",
    ):
        assert fragment in sql, fragment


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0044_one_closing_read_and_append_only_in_postgres() -> None:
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
                    "id": generation_id, "hash": "a" * 64, "doc": "b" * 64, "b0": "c" * 64,
                    "cal": "d" * 64, "calendar": str(calendar).replace("'", '"'),
                    "start": start, "end": date.fromisoformat(calendar[1007]),
                    "terminal": date.fromisoformat(calendar[-1]), "now": now,
                },
            )
            read = text("""
                INSERT INTO paper_shadow_generation_reads
                  (id, generation_id, manifest_hash, read_kind, session_index, read_session,
                   evidence_cutoff, status, winner, reason_codes, report, report_hash,
                   created_at)
                VALUES (:id, :generation, :manifest, :kind, :index, :session, :now,
                        :status, NULL, CAST(:reasons AS jsonb), '{}'::jsonb, :hash, :now)
            """)
            base = {"generation": generation_id, "manifest": "a" * 64, "session": start,
                    "now": now}
            connection.execute(read, {**base, "id": uuid.uuid4(), "kind": "EARLY_STOP",
                                      "index": 10, "status": "INCOMPLETE",
                                      "reasons": '["SHADOW_GENERATION_SAFETY_STOP"]',
                                      "hash": "e" * 64})
            nested = connection.begin_nested()
            with pytest.raises(DBAPIError):
                connection.execute(read, {**base, "id": uuid.uuid4(), "kind": "TERMINAL",
                                          "index": 1070, "status": "INCOMPLETE",
                                          "reasons": "[]", "hash": "f" * 64})
            nested.rollback()
            nested = connection.begin_nested()
            with pytest.raises(DBAPIError):
                connection.execute(text(
                    "UPDATE paper_shadow_generation_manifests SET state='COMPLETE'"
                ))
            nested.rollback()
        finally:
            transaction.rollback()
    engine.dispose()
