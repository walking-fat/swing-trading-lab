"""0049 (W-31): partial index on the CLOSED rows of paper_exit_events."""

from __future__ import annotations

import io
import os

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0049_exit_events_closed_idx"
PREVIOUS = "0048_planner_cut_times"
INDEX = "ix_paper_exit_events_closed"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0049_follows_0048_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-34's 0050_wide_paper_universe follows 0049 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0049_adds_only_the_partial_index_in_the_migration_transaction() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    assert (f"CREATE INDEX {INDEX} ON paper_exit_events (trade_plan_id, occurred_at) "
            "WHERE phase = 'CLOSED';") in sql
    assert "CONCURRENTLY" not in sql  # small table: a plain build inside the transaction
    for forbidden in ("ALTER TABLE", "UPDATE paper_exit_events", "INSERT INTO paper_exit_events",
                      "DELETE FROM"):
        assert forbidden not in sql, forbidden
    assert sql.index("CREATE INDEX") < sql.index("UPDATE alembic_version")
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert f"DROP INDEX {INDEX};" in downgrade
    assert "paper_exit_events" not in downgrade.replace(INDEX, "")


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0049_downgrade_upgrade_round_trip() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    config = Config("alembic.ini")

    def state() -> tuple[str, str | None]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            definition = connection.execute(text(
                "SELECT pg_get_indexdef(index.indexrelid) FROM pg_index index "
                "JOIN pg_class class ON class.oid = index.indexrelid WHERE class.relname = :name"
            ), {"name": INDEX}).scalar()
        return str(version), definition

    try:
        version, definition = state()
        assert version == ALEMBIC_HEAD
        assert definition is not None and definition.endswith(
            "USING btree (trade_plan_id, occurred_at) WHERE ((phase)::text = 'CLOSED'::text)"
        )
        command.downgrade(config, PREVIOUS)
        assert state() == (PREVIOUS, None)
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, definition)
    finally:
        command.upgrade(config, "head")
        engine.dispose()
