"""The test runner must never create/drop a database on the ordinary app service."""

from __future__ import annotations

import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.engine import make_url

from scripts import run_postgres_checks as runner

ADMIN = "postgresql+psycopg://swing:integration-only@integration-postgres:5432/postgres"


@pytest.mark.parametrize("url", [
    ADMIN.replace("@integration-postgres", "@postgres"),
    ADMIN.replace("/postgres", "/swing"),
    ADMIN.replace(":5432/", ":5433/"),
    ADMIN + "?host=postgres",
    ADMIN.replace("postgresql+psycopg", "postgresql"),
])
def test_rejects_ordinary_database_and_connection_overrides_before_connecting(
    monkeypatch: pytest.MonkeyPatch, url: str,
) -> None:
    monkeypatch.setenv("INTEGRATION_ADMIN_DATABASE_URL", url)
    connect = MagicMock()
    monkeypatch.setattr(runner, "create_engine", connect)
    with pytest.raises(ValueError, match="isolated"):
        runner.run_checks()
    connect.assert_not_called()


@pytest.mark.parametrize("returncodes", [(0, 0), (1,), (0, 2)])
def test_run_uses_fresh_guarded_database_and_cleans_it_after_success_or_failure(
    monkeypatch: pytest.MonkeyPatch, returncodes: tuple[int, ...],
) -> None:
    monkeypatch.setenv("INTEGRATION_ADMIN_DATABASE_URL", ADMIN)
    monkeypatch.setenv("DATABASE_URL", "ordinary-database-must-not-be-used")
    engine = MagicMock()
    monkeypatch.setattr(runner, "create_engine", lambda *args, **kwargs: engine)
    commands: list[tuple[list[str], dict[str, str]]] = []
    codes = iter(returncodes)

    def execute(command, *, cwd, env, check):
        assert cwd.name == "backend" and check is False
        commands.append((command, env))
        return SimpleNamespace(returncode=next(codes))

    monkeypatch.setattr(runner.subprocess, "run", execute)
    assert runner.run_checks() == returncodes[-1]
    assert len(commands) == len(returncodes)
    assert commands[0][0][1:] == ["-m", "alembic", "upgrade", "head"]
    if len(commands) == 2:
        assert commands[1][0][1:] == ["-m", "pytest", "-p", "no:cacheprovider"]
    environment = commands[0][1]
    target = make_url(environment["DATABASE_URL"])
    assert target.host == "integration-postgres"
    assert re.fullmatch(r"swing_ui_positions_[0-9a-f]{32}", target.database)
    assert environment["RUN_POSTGRES_INTEGRATION"] == "1"
    assert environment["RUN_UI_POSTGRES_INTEGRATION"] == "1"
    assert environment["LIVE_EXECUTION_ENABLED"] == "false"
    assert environment["PAPER_ORDER_SUBMISSION_ENABLED"] == "false"
    assert environment["PROVIDER_CONNECTIVITY_ENABLED"] == "false"
    assert "INTEGRATION_ADMIN_DATABASE_URL" not in environment
    assert os.environ["DATABASE_URL"] == "ordinary-database-must-not-be-used"
    statements = [call.args[0] for call in engine.connect.return_value.__enter__()
                  .exec_driver_sql.call_args_list]
    assert statements == [f'CREATE DATABASE "{target.database}"',
                          f'DROP DATABASE "{target.database}" WITH (FORCE)']
    engine.dispose.assert_called_once()


def test_subprocess_exception_still_drops_only_created_database(monkeypatch) -> None:
    monkeypatch.setenv("INTEGRATION_ADMIN_DATABASE_URL", ADMIN)
    engine = MagicMock()
    monkeypatch.setattr(runner, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(runner.subprocess, "run", MagicMock(side_effect=OSError("unavailable")))
    with pytest.raises(OSError):
        runner.run_checks()
    statements = engine.connect.return_value.__enter__().exec_driver_sql.call_args_list
    created = statements[0].args[0].removeprefix("CREATE DATABASE ")
    assert statements[1].args[0] == f"DROP DATABASE {created} WITH (FORCE)"
    engine.dispose.assert_called_once()


def test_failed_creation_never_drops_an_existing_database(monkeypatch) -> None:
    monkeypatch.setenv("INTEGRATION_ADMIN_DATABASE_URL", ADMIN)
    engine = MagicMock()
    execute = engine.connect.return_value.__enter__().exec_driver_sql
    execute.side_effect = RuntimeError("creation failed")
    monkeypatch.setattr(runner, "create_engine", lambda *args, **kwargs: engine)
    with pytest.raises(RuntimeError):
        runner.run_checks()
    assert execute.call_count == 1
    assert execute.call_args.args[0].startswith("CREATE DATABASE ")
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("variable", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGPORT"])
def test_libpq_overrides_are_rejected_before_any_connection(monkeypatch, variable) -> None:
    monkeypatch.setenv("INTEGRATION_ADMIN_DATABASE_URL", ADMIN)
    monkeypatch.setenv(variable, "untrusted-override")
    connect = MagicMock()
    monkeypatch.setattr(runner, "create_engine", connect)
    with pytest.raises(ValueError, match="libpq"):
        runner.run_checks()
    connect.assert_not_called()
