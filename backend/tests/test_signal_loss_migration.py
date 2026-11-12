"""0047: append-only W-17 signal-loss telemetry tables (rollup rows and skip cycles)."""

from __future__ import annotations

import io

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0047_signal_loss_sessions"
PREVIOUS = "0046_generation_closures"


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def test_0047_follows_0046_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-19's 0048_planner_cut_times follows 0047 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32  # alembic_version.version_num is varchar(32)


def test_0047_creates_two_append_only_tables_and_touches_no_existing_row() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        "CREATE TABLE signal_loss_sessions",
        "CREATE TABLE paper_quote_skip_cycles",
        "ck_signal_loss_session_reconciles",
        "jsonb_array_length(plans) = plans_published",
        "ck_quote_skip_cycle_counts",
        "skip_count > 0 OR coverage_marker",
        "cycle_id varchar(64) NOT NULL UNIQUE",
        "signal_loss_sessions_append_only",
        "signal_loss_sessions_no_truncate",
        "paper_quote_skip_cycles_append_only",
        "paper_quote_skip_cycles_no_truncate",
    ):
        assert fragment in sql, fragment
    for forbidden in ("UPDATE paper_", "UPDATE trade_", "INSERT INTO paper_",
                      "INSERT INTO trade_", "ALTER TABLE"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0047 downgrade refused" in downgrade
