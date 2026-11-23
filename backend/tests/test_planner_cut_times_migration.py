"""0048 (W-19): nullable cut start/finish columns on planner_runtime_state."""

from __future__ import annotations

import io

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0048_planner_cut_times"
PREVIOUS = "0047_signal_loss_sessions"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0048_follows_0047_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-31's 0049_exit_events_closed_idx follows 0048 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0048_adds_three_nullable_columns_and_touches_no_row() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "ALTER TABLE planner_runtime_state",
        "ADD COLUMN last_cut_signal_session date,",
        "ADD COLUMN last_cut_started_at timestamptz,",
        "ADD COLUMN last_cut_finished_at timestamptz,",
        "ck_planner_cut_times",
        "last_cut_finished_at >= last_cut_started_at",
    ):
        assert fragment in sql, fragment
    statement = sql.split("ALTER TABLE planner_runtime_state", 1)[1].split(";", 1)[0]
    for column in ("last_cut_signal_session date,", "last_cut_started_at timestamptz,",
                   "last_cut_finished_at timestamptz,"):
        assert f"ADD COLUMN {column}" in statement  # nullable, no default: no table rewrite
    for forbidden in ("DEFAULT", "DROP "):
        assert forbidden not in statement, forbidden
    for forbidden in ("UPDATE planner_runtime_state", "INSERT INTO planner_runtime_state"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "DROP COLUMN last_cut_started_at" in downgrade
