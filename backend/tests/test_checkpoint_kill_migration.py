"""0051 (W-47 Part A): the append-only CP1-4 Kill 2 record."""

from __future__ import annotations

import io
import os

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0051_checkpoint_kill_record"
PREVIOUS = "0050_wide_paper_universe"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0051_follows_0050_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # Kill 3's 0052_checkpoint_kill3_record follows 0051 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32


def test_0051_adds_one_append_only_table_and_touches_no_row() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "CREATE TABLE paper_checkpoint_kill_assessments",
        "rule = 'DOCS19_KILL_2'",
        "policy_version = 'cp1-4-kill2-v1'",
        "'READING_100', 'READING_100_UNKNOWN', 'BREACH', 'GAP_OPENED'",
        "kind <> 'BREACH' OR average_r < -0.10",
        "kind <> 'BREACH' OR triggering_trade_count >= 100",
        "CREATE UNIQUE INDEX ux_paper_checkpoint_kill_assessments_one_breach",
        "WHERE kind = 'BREACH'",
        "paper_checkpoint_kill_assessments_append_only",
        "paper_checkpoint_kill_assessments_no_truncate",
        "prevent_m2_journal_mutation()",
        "cumulative_r numeric,",  # no scale cap: full precision
    ):
        assert fragment in sql, fragment
    for forbidden in ("UPDATE paper", "UPDATE trade", "DELETE FROM", "INSERT INTO paper",
                      "ALTER TABLE"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0051 downgrade refused" in downgrade
    assert "DROP TABLE paper_checkpoint_kill_assessments" in downgrade


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0051_downgrade_upgrade_round_trip_while_empty() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    config = Config("alembic.ini")

    def state() -> tuple[str, bool]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            table = connection.execute(text(
                "SELECT to_regclass('paper_checkpoint_kill_assessments') IS NOT NULL"
            )).scalar()
        return str(version), bool(table)

    try:
        assert state() == (ALEMBIC_HEAD, True)
        command.downgrade(config, PREVIOUS)
        assert state() == (PREVIOUS, False)
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, True)
    finally:
        command.upgrade(config, "head")
        engine.dispose()
