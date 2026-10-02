"""Shadow assessment open-position count: latest CHAMPION_PAPER checkpoint only."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text

from swing_trading_assistant.strategy.shadow_repository import (
    CHAMPION_OPEN_POSITION_COUNT_SQL,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL"
)

# The pre-2026-10-02 query: correct, but quadratic in production volume.
LEGACY_CORRELATED_SQL = """
SELECT count(*) FROM paper_broker_checkpoints checkpoint
JOIN portfolios portfolio ON portfolio.id=checkpoint.portfolio_id
JOIN paper_position_snapshot_items item
  ON item.snapshot_id=checkpoint.position_snapshot_id
WHERE portfolio.portfolio_key='CHAMPION_PAPER'
  AND item.quantity <> 0
  AND checkpoint.id = (
    SELECT latest.id FROM paper_broker_checkpoints latest
    WHERE latest.portfolio_id=checkpoint.portfolio_id
    ORDER BY latest.broker_observed_at DESC, latest.id DESC
    LIMIT 1)
"""

T0 = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)


def _shadow_tables(connection):
    # Temp tables shadow public ones for this connection only, copying the
    # migrated column types and the production indexes the query can use.
    columns = {
        "portfolios": "id, portfolio_key",
        "paper_broker_checkpoints": "id, portfolio_id, position_snapshot_id, status, "
        "broker_observed_at",
        "paper_position_snapshot_items": "id, snapshot_id, instrument_id, quantity",
    }
    for table, selected in columns.items():
        connection.execute(text(
            f"CREATE TEMP TABLE {table} AS SELECT {selected} "
            f"FROM public.{table} WITH NO DATA"
        ))
    for statement in (
        "ALTER TABLE portfolios ADD PRIMARY KEY (id)",
        "ALTER TABLE portfolios ADD UNIQUE (portfolio_key)",
        "ALTER TABLE paper_broker_checkpoints ADD PRIMARY KEY (id)",
        "ALTER TABLE paper_broker_checkpoints ADD UNIQUE (position_snapshot_id)",
        "CREATE INDEX ON paper_broker_checkpoints (portfolio_id, status, broker_observed_at)",
        "ALTER TABLE paper_position_snapshot_items ADD PRIMARY KEY (id)",
        "ALTER TABLE paper_position_snapshot_items ADD UNIQUE (snapshot_id, instrument_id)",
    ):
        connection.execute(text(statement))


def _portfolio(connection, key):
    identity = uuid4()
    connection.execute(text("INSERT INTO portfolios VALUES (:id,:key)"),
                       {"id": identity, "key": key})
    return identity


def _checkpoint(connection, portfolio, at, quantities, *, identity=None):
    snapshot = uuid4()
    connection.execute(
        text("INSERT INTO paper_broker_checkpoints VALUES (:id,:portfolio,:snapshot,'CLEAR',:at)"),
        {"id": identity or uuid4(), "portfolio": portfolio, "snapshot": snapshot, "at": at},
    )
    for quantity in quantities:
        connection.execute(
            text("INSERT INTO paper_position_snapshot_items VALUES (:id,:snapshot,:instrument,:q)"),
            {"id": uuid4(), "snapshot": snapshot, "instrument": uuid4(), "q": Decimal(quantity)},
        )


def _counts(connection):
    return tuple(
        connection.execute(text(sql)).scalar_one()
        for sql in (CHAMPION_OPEN_POSITION_COUNT_SQL, LEGACY_CORRELATED_SQL)
    )


@pytest.fixture
def connection():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection:
            _shadow_tables(connection)
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


def test_count_matches_legacy_semantics_for_latest_checkpoint(connection):
    assert _counts(connection) == (0, 0)
    champion = _portfolio(connection, "CHAMPION_PAPER")
    other = _portfolio(connection, "OTHER_PAPER")
    assert _counts(connection) == (0, 0)
    _checkpoint(connection, champion, T0, ["5", "3", "1"])
    _checkpoint(connection, champion, T0 + timedelta(minutes=1), ["2", "0"])
    # Same broker_observed_at: the higher id wins, as in the legacy ordering.
    latest_at = T0 + timedelta(minutes=2)
    _checkpoint(connection, champion, latest_at, ["4", "4", "4", "4"],
                identity=UUID(int=1))
    _checkpoint(connection, champion, latest_at, ["7", "0", "9"], identity=UUID(int=2))
    # A later checkpoint of another portfolio never counts.
    _checkpoint(connection, other, T0 + timedelta(hours=1), ["1"] * 6)
    assert _counts(connection) == (2, 2)
    # A newer flat snapshot reports zero even though older ones held positions.
    _checkpoint(connection, champion, T0 + timedelta(minutes=3), ["0", "0"])
    assert _counts(connection) == (0, 0)
    _checkpoint(connection, champion, T0 + timedelta(minutes=4), [])
    assert _counts(connection) == (0, 0)


def test_count_plan_selects_latest_checkpoint_once(connection):
    champion = _portfolio(connection, "CHAMPION_PAPER")
    for minute in range(200):
        _checkpoint(connection, champion, T0 + timedelta(minutes=minute), ["1", "0", "2"])
    connection.execute(text("ANALYZE portfolios"))
    connection.execute(text("ANALYZE paper_broker_checkpoints"))
    connection.execute(text("ANALYZE paper_position_snapshot_items"))
    assert _counts(connection) == (2, 2)
    plan = "\n".join(connection.execute(
        text("EXPLAIN " + CHAMPION_OPEN_POSITION_COUNT_SQL)
    ).scalars())
    # The latest checkpoint is an uncorrelated InitPlan evaluated once, never a
    # correlated SubPlan re-sorting checkpoints for each snapshot item row.
    assert "InitPlan" in plan
    assert "SubPlan" not in plan
    legacy = "\n".join(connection.execute(text("EXPLAIN " + LEGACY_CORRELATED_SQL)).scalars())
    assert "SubPlan" in legacy
