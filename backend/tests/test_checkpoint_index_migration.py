"""0040: concurrent latest-checkpoint index, reversible and repairable."""

from __future__ import annotations

import io
import os
import re

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from swing_trading_assistant.readiness import ALEMBIC_HEAD

INDEX = "ix_paper_broker_checkpoints_portfolio_latest"
PREVIOUS = "0039_owner_position_advice"


def _offline(*args: str) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if args[0] == "upgrade":
        command.upgrade(config, args[1], sql=True)
    else:
        command.downgrade(config, args[1], sql=True)
    return output.getvalue()


def test_0040_follows_0039_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision("0040_checkpoint_latest_idx").down_revision == PREVIOUS
    assert script.get_revision("0041_exit_stop_replace").down_revision == (
        "0040_checkpoint_latest_idx"
    )
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert "0040_checkpoint_latest_idx" in chain


def test_0040_builds_and_drops_the_index_concurrently_outside_a_transaction() -> None:
    upgrade = _offline("upgrade", f"{PREVIOUS}:head")
    create = re.search(
        rf"COMMIT;\s+CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON paper_broker_checkpoints "
        r"\(portfolio_id, broker_observed_at DESC, id DESC\);\s+BEGIN;", upgrade,
    )
    assert create is not None
    # The version row moves only after the index statement.
    assert upgrade.index("UPDATE alembic_version") > create.end()
    downgrade = _offline("downgrade", f"head:{PREVIOUS}")
    assert re.search(
        rf"COMMIT;\s+DROP INDEX CONCURRENTLY IF EXISTS {INDEX};\s+BEGIN;", downgrade,
    )
    assert "paper_broker_checkpoints" not in downgrade.replace(INDEX, "")


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0040_downgrade_upgrade_round_trip_and_invalid_index_repair() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], isolation_level="AUTOCOMMIT")
    config = Config("alembic.ini")

    def state() -> tuple[str, str | None, bool | None]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            row = connection.execute(text(
                "SELECT pg_get_indexdef(index.indexrelid), index.indisvalid FROM pg_index index "
                "JOIN pg_class class ON class.oid = index.indexrelid WHERE class.relname = :name"
            ), {"name": INDEX}).one_or_none()
        return str(version), None if row is None else row[0], None if row is None else row[1]

    try:
        version, definition, valid = state()
        assert version == ALEMBIC_HEAD and valid is True
        assert definition is not None and definition.endswith(
            "USING btree (portfolio_id, broker_observed_at DESC, id DESC)"
        )
        command.downgrade(config, PREVIOUS)
        assert state() == (PREVIOUS, None, None)
        # An interrupted concurrent build leaves an INVALID index and the old version.
        with engine.connect() as connection:
            connection.execute(text(
                f"CREATE INDEX {INDEX} ON paper_broker_checkpoints (portfolio_id)"
            ))
            connection.execute(text(
                "UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:name AS regclass)"
            ), {"name": INDEX})
        assert state()[2] is False
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, definition, True)
    finally:
        command.upgrade(config, "head")
        engine.dispose()
