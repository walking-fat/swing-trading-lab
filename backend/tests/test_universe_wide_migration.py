"""0050 (W-34): wide Paper universe constraints and frozen plan origins."""

from __future__ import annotations

import io
import os

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0050_wide_paper_universe"
PREVIOUS = "0049_exit_events_closed_idx"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0050_follows_0049_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-47's 0051_checkpoint_kill_record follows 0050 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32


def test_0050_changes_only_constraints_and_adds_one_append_only_table() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "nomination_count BETWEEN 0 AND 500",
        "liquidity_rank BETWEEN 1 AND 500",
        "'paper-research-dynamic-300-v1'",
        "target_size = 300",
        "dynamic_count BETWEEN 0 AND 99",  # the 100 policy keeps its bound
        "CREATE TABLE paper_plan_universe_origins",
        "paper_plan_universe_origins_append_only",
        "paper_plan_universe_origins_no_truncate",
        "'core', 'dynamic_1_46', 'dynamic_47_246'",
    ):
        assert fragment in sql, fragment
    for forbidden in ("UPDATE paper_universe_releases", "DELETE FROM", "INSERT INTO paper",
                      "UPDATE universe_"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0050 downgrade refused" in downgrade
    assert "DROP TABLE paper_plan_universe_origins" in downgrade
    assert "liquidity_rank BETWEEN 1 AND 100" in downgrade


_CHECKS = """
    SELECT conrelid::regclass::text || ':' || pg_get_constraintdef(oid)
    FROM pg_constraint
    WHERE contype = 'c' AND conrelid IN (
      'paper_universe_releases'::regclass, 'universe_nominations'::regclass,
      'universe_discovery_runs'::regclass)
    ORDER BY 1
"""


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_0050_downgrade_upgrade_round_trip() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    config = Config("alembic.ini")

    def state() -> tuple[str, set[str], bool]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            checks = set(connection.execute(text(_CHECKS)).scalars())
            table = connection.execute(text(
                "SELECT to_regclass('paper_plan_universe_origins') IS NOT NULL"
            )).scalar()
        return str(version), checks, bool(table)

    try:
        version, head_checks, table = state()
        assert version == ALEMBIC_HEAD and table
        assert any("liquidity_rank <= 500" in check for check in head_checks)
        command.downgrade(config, PREVIOUS)
        previous_version, previous_checks, previous_table = state()
        assert (previous_version, previous_table) == (PREVIOUS, False)
        assert any("liquidity_rank <= 100" in check for check in previous_checks)
        assert any("(target_size = 100)" in check for check in previous_checks)
        assert not any("300" in check for check in previous_checks)
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, head_checks, True)
    finally:
        command.upgrade(config, "head")
        engine.dispose()
