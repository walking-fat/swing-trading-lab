from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_037_empty_exit_recovery_query_is_typed_for_postgresql() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(engine, class_=Session, expire_on_commit=False)
    try:
        recovered = PostgresPaperExitJournal(factory).list_recoverable_exits()
    finally:
        engine.dispose()

    assert isinstance(recovered, tuple)
