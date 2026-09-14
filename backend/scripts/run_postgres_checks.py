"""Run both PostgreSQL test groups in a fresh, disposable test-only database."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


def run_checks() -> int:
    if any(key.startswith("PG") and value for key, value in os.environ.items()):
        raise ValueError("Integration checks do not permit inherited libpq overrides.")
    admin = make_url(os.environ["INTEGRATION_ADMIN_DATABASE_URL"])
    if (
        admin.drivername != "postgresql+psycopg"
        or admin.host != "integration-postgres"
        or admin.port not in {None, 5432}
        or admin.database != "postgres"
        or admin.query
    ):
        raise ValueError("Integration checks require the isolated integration-postgres service.")
    database = "swing_ui_positions_" + uuid.uuid4().hex
    environment = {
        **os.environ,
        "DATABASE_URL": admin.set(database=database).render_as_string(hide_password=False),
        "RUN_POSTGRES_INTEGRATION": "1",
        "RUN_UI_POSTGRES_INTEGRATION": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    environment.pop("INTEGRATION_ADMIN_DATABASE_URL", None)
    root = Path(__file__).resolve().parents[1]
    engine = create_engine(admin, isolation_level="AUTOCOMMIT")
    created = False
    try:
        with engine.connect() as connection:
            # The identifier consists only of a fixed prefix and a generated UUID.
            connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
            created = True
        for command in (
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"],
        ):
            result = subprocess.run(command, cwd=root, env=environment, check=False)
            if result.returncode:
                return result.returncode
        return 0
    finally:
        try:
            if created:
                with engine.connect() as connection:
                    connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
        finally:
            engine.dispose()


def main() -> int:
    try:
        return run_checks()
    except Exception as error:
        # Avoid printing connection URLs or inherited credentials on failure.
        print(f"Integration checks failed: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
