"""W-20 explain command against the real schema: read-only engine and every tool's SQL."""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import explain as ex
from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory

pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                                reason="requires isolated PostgreSQL")

NOW = datetime(2026, 11, 20, 22, 0, tzinfo=UTC)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    settings = Settings.from_env({"DATABASE_URL": os.environ["DATABASE_URL"]})
    made = build_session_factory(settings, connect_args=ex.READ_ONLY_CONNECT_ARGS)
    engine = made.kw["bind"]
    assert engine.url.database.startswith("swing_ui_positions_")
    yield made
    engine.dispose()


def test_engine_alone_refuses_writes(factory):
    with factory() as session, pytest.raises(DBAPIError, match="read-only transaction"):
        session.execute(text("DELETE FROM trade_plans"))


def test_executor_refuses_writes_even_when_a_tool_tries(factory):
    execute = ex.read_only_executor(factory)
    with pytest.raises(DBAPIError, match="read-only transaction"):
        execute(lambda run: {"rows": run(
            "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
            "calendar_version, ingested_at) VALUES ('2026-11-20', now(), now(), 'x', 'x', now())"
            " RETURNING session_date", {})})
    with factory() as session:
        assert session.execute(text("SHOW default_transaction_read_only")).scalar() == "on"
        assert session.execute(text("SELECT count(*) FROM market_sessions")).scalar() == 0


def test_every_tool_runs_against_the_real_schema(factory):
    executor = ex.read_only_executor(factory)
    dispatch = ex.make_dispatcher(executor, ex.ToolContext(now=NOW))
    inputs = {
        "open_positions": {}, "strategy_status": {}, "scorecard_summary": {},
        "system_status": {},
        "plans_in_range": {"start_date": "2026-09-01", "end_date": "2026-11-20"},
        "closed_trades": {"start_date": "2026-09-01", "end_date": "2026-11-20"},
        "signal_loss": {"start_date": "2026-09-01", "end_date": "2026-11-20"},
        "trade_detail": {"symbol": "TMO", "lookback_days": 90},
        "daily_bars": {"symbol": "TMO", "start_date": "2026-11-01", "end_date": "2026-11-20"},
    }
    assert set(inputs) == set(ex.TOOLS_BY_NAME)
    for name, raw in inputs.items():
        outcome = dispatch(name, raw)
        assert outcome.is_error is False, (name, outcome.content)
        assert json.loads(outcome.content)["truncated"] is False


def test_statement_timeout_surfaces_as_sqlstate_57014_and_is_reported_as_timed_out(factory):
    """W-30: how a statement timeout really arrives through SQLAlchemy and psycopg."""
    from psycopg import errors as pg_errors
    from sqlalchemy.exc import OperationalError

    executor = ex.read_only_executor(factory)

    def slow(run):
        run("SELECT set_config('statement_timeout', '50', true)", {})
        return {"rows": run("SELECT pg_sleep(2)", {})}

    with pytest.raises(OperationalError) as caught:
        executor(slow)
    assert isinstance(caught.value.orig, pg_errors.QueryCanceled)
    assert caught.value.orig.sqlstate == "57014"
    assert ex.is_statement_timeout(caught.value)

    def slow_executor(work):
        return executor(lambda run: (slow(run), work(run))[1])

    dispatch = ex.make_dispatcher(slow_executor, ex.ToolContext(now=NOW))
    first, second = dispatch("system_status", {}), dispatch("open_positions", {})
    assert json.loads(first.content)["error"] == "QUERY_TIMED_OUT"
    assert second.stop_run == ex.QUERY_TIMEOUT_STOP
    assert "SELECT" not in first.content + second.content
    # A different database error is not mistaken for a timeout.
    with pytest.raises(DBAPIError) as other:
        executor(lambda run: {"rows": run("SELECT 1/0", {})})
    assert not ex.is_statement_timeout(other.value)


def test_plan_id_and_list_parameters_bind_on_postgres(factory):
    """The SQL that runs only when a symbol has plans, with array parameters."""
    scope = {"plan_ids": [str(uuid.uuid4())], "as_of": NOW}

    def work(run):
        return {sql: run(sql, scope) for sql in (
            ex.PLAN_META_SQL, ex.EXIT_COMMANDS_SQL, ex.EXIT_PHASES_SQL)} | {
            "open": run(ex.OPEN_POSITIONS_SQL, {"as_of": NOW, "limit": 51,
                                                "exit_purposes": list(ex.EXIT_PURPOSES)})}

    results = ex.read_only_executor(factory)(work)
    assert all(rows == [] for rows in results.values())
