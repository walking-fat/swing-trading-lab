from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.config import Settings
from swing_trading_assistant.readiness import ALEMBIC_HEAD, check_database

ROOT = Path(__file__).resolve().parents[1]


class _Connection:
    def __init__(self, revision: str) -> None:
        self.revision = revision

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, statement: object) -> Mock:
        result = Mock()
        if "alembic_version" in str(statement):
            result.scalar_one_or_none.return_value = self.revision
        return result


class _Engine:
    def __init__(self, revision: str | None = None, error: bool = False) -> None:
        self.revision = revision
        self.error = error

    def connect(self) -> _Connection:
        if self.error:
            raise SQLAlchemyError("database details must remain sanitized")
        assert self.revision is not None
        return _Connection(self.revision)

    def dispose(self) -> None:
        return None


class ReadinessTest(unittest.TestCase):
    def test_readiness_tracks_the_current_migration_head(self) -> None:
        scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
        self.assertEqual(ALEMBIC_HEAD, scripts.get_current_head())

    def test_current_database_is_ready(self) -> None:
        with patch(
            "swing_trading_assistant.readiness.create_engine",
            return_value=_Engine(ALEMBIC_HEAD),
        ):
            result = check_database(Settings.from_env({}))
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.revision, ALEMBIC_HEAD)

    def test_unavailable_and_stale_databases_are_not_ready(self) -> None:
        with patch(
            "swing_trading_assistant.readiness.create_engine",
            return_value=_Engine(error=True),
        ):
            unavailable = check_database(Settings.from_env({}))
        with patch(
            "swing_trading_assistant.readiness.create_engine",
            return_value=_Engine("0001_m1_foundation"),
        ):
            stale = check_database(Settings.from_env({}))
        self.assertEqual(unavailable.status, "unavailable")
        self.assertEqual(unavailable.revision, "unknown")
        self.assertEqual(stale.status, "migration_required")
