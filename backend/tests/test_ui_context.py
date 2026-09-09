import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.ui_api.context import PostgresContextRepository


@pytest.mark.skipif(
    os.environ.get("RUN_UI_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated UI PostgreSQL database",
)
def test_system_reports_latest_scoped_breakers_and_never_infers_process_health():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    metadata = MetaData()
    metadata.reflect(engine, only=["circuit_breaker_events"])
    table = metadata.tables["circuit_breaker_events"]
    now = datetime(2100, 1, 1, tzinfo=UTC)
    kind = "UI_TEST_" + uuid4().hex
    repository = PostgresContextRepository(sessionmaker(bind=engine))

    def seed(state, version, scope_key="PAPER_EXECUTION"):
        with engine.begin() as connection:
            connection.execute(
                table.insert(),
                dict(
                    id=uuid4(),
                    scope_type="SYSTEM",
                    scope_key=scope_key,
                    breaker_type=kind,
                    event_version=version,
                    state=state,
                    reason_code="TEST_REASON",
                    event_hash="f" * 64,
                    evidence={},
                    idempotency_key=uuid4().hex,
                    occurred_at=now,
                ),
            )

    seed("OPEN", 1)
    view = repository.system(now=now)
    assert any(item.kind == kind for item in view.alerts)
    assert all(source.process_health == "UNKNOWN" for source in view.sources)
    seed("CLOSED", 2)
    seed("OPEN", 1, "UNRELATED_SYSTEM")
    assert not any(item.kind == kind for item in repository.system(now=now).alerts)
    engine.dispose()
