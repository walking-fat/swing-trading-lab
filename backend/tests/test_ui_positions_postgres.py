"""Run only against a disposable migrated database named swing_ui_positions_*.

This test deliberately seeds contradictory and incomplete broker observations.
They are never fixtures for the running UI or a production broker database.
"""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, event, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.ui_api.positions import PostgresPositionsRepository


@pytest.mark.skipif(
    os.environ.get("RUN_UI_POSTGRES_INTEGRATION") != "1",
    reason="requires the isolated UI PostgreSQL test database",
)
def test_correlated_holdings_query_and_no_fallback_to_old_complete_data():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    metadata = MetaData()
    metadata.reflect(
        engine,
        only=[
            "instruments",
            "paper_account_observations",
            "paper_position_snapshots",
            "paper_position_snapshot_items",
            "paper_broker_checkpoints",
        ],
    )
    instrument = uuid4()
    symbol = "UI" + instrument.hex[:10].upper()
    with engine.begin() as conn:
        previous = conn.execute(
            text("SELECT max(broker_observed_at) FROM paper_broker_checkpoints")
        ).scalar_one()
        at = max(
            previous or datetime(2060, 1, 5, tzinfo=UTC), datetime(2060, 1, 5, tzinfo=UTC)
        ) + timedelta(days=1)
        portfolio = conn.execute(
            text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")
        ).scalar_one()
        conn.execute(
            metadata.tables["instruments"].insert(),
            dict(
                id=instrument,
                symbol=symbol,
                asset_type="STOCK",
                exchange="NASDAQ",
                created_at=at,
            ),
        )

    def seed(observed, *, complete=True, quantity=5):
        account, snapshot, checkpoint = uuid4(), uuid4(), uuid4()
        evidence = checkpoint.hex * 2
        actual = {str(instrument): str(quantity)} if quantity else {}
        with engine.begin() as conn:
            conn.execute(
                metadata.tables["paper_account_observations"].insert(),
                dict(
                    id=account,
                    portfolio_id=portfolio,
                    broker="ALPACA_PAPER",
                    is_complete=True,
                    cash=9500,
                    equity=10000,
                    non_marginable_buying_power=9500,
                    trading_blocked=False,
                    account_blocked=False,
                    trade_suspended_by_user=False,
                    broker_observed_at=observed,
                    ingested_at=observed,
                    content_hash=evidence,
                ),
            )
            conn.execute(
                metadata.tables["paper_position_snapshots"].insert(),
                dict(
                    id=snapshot,
                    portfolio_id=portfolio,
                    broker="ALPACA_PAPER",
                    is_complete=complete,
                    broker_observed_at=observed,
                    ingested_at=observed,
                    content_hash=evidence,
                    raw_snapshot={},
                ),
            )
            if quantity:
                conn.execute(
                    metadata.tables["paper_position_snapshot_items"].insert(),
                    dict(
                        id=uuid4(),
                        snapshot_id=snapshot,
                        instrument_id=instrument,
                        quantity=quantity,
                        average_entry=100,
                        available_quantity=quantity,
                        current_price=90,
                        market_value=quantity * 90,
                    ),
                )
            conn.execute(
                metadata.tables["paper_broker_checkpoints"].insert(),
                dict(
                    id=checkpoint,
                    portfolio_id=portfolio,
                    account_observation_id=account,
                    position_snapshot_id=snapshot,
                    broker="ALPACA_PAPER",
                    account_status="ACTIVE",
                    currency="USD",
                    required_notional=0,
                    status="CLEAR" if complete else "MISMATCH",
                    expected_positions=actual,
                    actual_positions=actual,
                    open_order_client_ids=[],
                    open_orders_complete=True,
                    recent_order_client_ids=[],
                    recent_orders_complete=True,
                    discrepancy_codes=[],
                    checkpoint_hash=evidence,
                    idempotency_key=evidence,
                    broker_observed_at=observed,
                    recorded_at=observed,
                    known_terminal_recent_orders_complete=True,
                    known_terminal_recent_orders_snapshot_hash=evidence,
                    known_terminal_recent_orders_observed_after=observed - timedelta(hours=1),
                    known_terminal_recent_orders_observed_through=observed,
                    recent_order_semantic_snapshot_hash=evidence,
                    known_open_orders_complete=True,
                    known_open_orders_snapshot_hash=evidence,
                    portfolio_commitment_snapshot_hash=evidence,
                ),
            )

    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    repository = PostgresPositionsRepository(sessionmaker(bind=engine))
    try:
        seed(at)
        event.listen(engine, "before_cursor_execute", record)
        view = repository.latest(now=at)
        event.remove(engine, "before_cursor_execute", record)
        assert view.total == 1 and view.account.equity == "10000.00000000"
        assert view.items[0].symbol == symbol and view.items[0].current_price == "90.00000000"
        assert view.items[0].plan_id is None and view.items[0].protection == "UNKNOWN"
        assert "READ ONLY" in queries[0]
        assert all(q.lstrip().upper().startswith(("SELECT", "SET")) for q in queries)
        assert repository.latest(now=at + timedelta(minutes=5)).freshness == "STALE"
        seed(at + timedelta(minutes=1), complete=False)
        assert repository.latest(now=at + timedelta(minutes=1)).availability == "UNAVAILABLE"
        seed(at + timedelta(minutes=2), quantity=0)
        empty = repository.latest(now=at + timedelta(minutes=2))
        assert empty.availability == "EMPTY" and empty.total == 0
    finally:
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_UI_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated UI PostgreSQL database",
)
def test_worker_position_mapping_persists_marks_without_changing_execution_evidence():
    from dataclasses import replace
    from decimal import Decimal

    from swing_trading_assistant.brokers.alpaca import AlpacaPaperPosition, AlpacaPositionSide
    from swing_trading_assistant.paper_worker_runtime import _position_lines
    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
        PreEntryBrokerCheckpointDraft,
    )

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    factory = sessionmaker(bind=engine)
    instrument = uuid4()
    symbol = "PM" + instrument.hex[:10].upper()
    with engine.begin() as connection:
        at = connection.execute(
            text("SELECT max(broker_observed_at) FROM paper_broker_checkpoints")
        ).scalar_one() + timedelta(days=1)
        portfolio = connection.execute(
            text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")
        ).scalar_one()
        connection.execute(
            text(
                "INSERT INTO instruments(id,symbol,asset_type,exchange,created_at) "
                "VALUES(:id,:symbol,'STOCK','NASDAQ',:at)"
            ),
            dict(id=instrument, symbol=symbol, at=at),
        )
    broker = AlpacaPaperPosition(
        asset_id="display-test",
        symbol=symbol,
        quantity=Decimal(5),
        available_quantity=Decimal(5),
        side=AlpacaPositionSide.LONG,
        average_entry_price=Decimal(100),
        current_price=Decimal(95),
        market_value=Decimal(475),
    )
    lines = _position_lines((broker,), {symbol: instrument})
    draft = PreEntryBrokerCheckpointDraft(
        portfolio_id=portfolio,
        broker="ALPACA_PAPER",
        account_status="ACTIVE",
        currency="USD",
        cash=Decimal(9500),
        equity=Decimal(9975),
        non_marginable_buying_power=Decimal(9500),
        trading_blocked=False,
        account_blocked=False,
        trade_suspended_by_user=False,
        account_is_complete=True,
        positions_are_complete=True,
        open_orders_are_complete=True,
        recent_orders_are_complete=True,
        positions=lines,
        expected_positions={},
        open_order_client_ids=(),
        recent_order_client_ids=(),
        required_notional=Decimal(0),
        broker_observed_at=at,
        recorded_at=at,
        idempotency_key=uuid4().hex,
    )
    repository = PostgresPaperExecutionRepository(factory)
    recorded = repository.record_pre_entry_checkpoint(draft)
    assert recorded.status == "MISMATCH"  # Unjournaled holding remains an execution mismatch.
    view = PostgresPositionsRepository(factory).latest(now=at)
    assert view.items[0].current_price == "95.00000000"
    assert Decimal(view.items[0].unrealized_pnl) == Decimal(-25)
    assert view.items[0].protection == "UNKNOWN"
    replay = repository.record_pre_entry_checkpoint(
        replace(
            draft,
            positions=(replace(lines[0], current_price=Decimal(999)),),
        )
    )
    assert not replay.created and replay.checkpoint_hash == recorded.checkpoint_hash
    assert (
        PostgresPositionsRepository(factory).latest(now=at).items[0].current_price == "95.00000000"
    )
    engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_UI_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated UI PostgreSQL database",
)
def test_blocked_postfill_preflight_persists_fresh_holdings_without_clearing_execution(monkeypatch):
    """Exercise the runtime→real checkpoint writer→UI path, not just display fixtures."""
    from dataclasses import replace
    from decimal import Decimal

    from test_paper_worker_runtime import CandidateContext, FakeBootstrapBroker, _pending, _plan

    from swing_trading_assistant.brokers.alpaca import AlpacaPaperPosition, AlpacaPositionSide
    from swing_trading_assistant.paper_worker_runtime import (
        PostgresPaperPreflightAdapter,
        PostgresPaperReconciliationInputSource,
        PostgresPendingPlanInputSource,
    )
    from swing_trading_assistant.persistence.paper_execution import PostgresPaperExecutionRepository
    from swing_trading_assistant.workflows.paper_bootstrap import PaperBootstrapWorkflow

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    factory = sessionmaker(bind=engine)
    repository = PostgresPaperExecutionRepository(factory)
    instrument = uuid4()
    symbol = "PF" + instrument.hex[:10].upper()
    with engine.begin() as connection:
        latest = connection.execute(
            text("SELECT max(broker_observed_at) FROM paper_broker_checkpoints")
        ).scalar_one()
        at = (latest or datetime(2060, 1, 5, tzinfo=UTC)) + timedelta(minutes=1)
        connection.execute(text(
            "INSERT INTO instruments(id,symbol,asset_type,exchange,created_at) "
            "VALUES(:id,:symbol,'EQUITY_OR_ETF','NYSE',:at)"
        ), dict(id=instrument, symbol=symbol, at=at))

    real_commitment = repository.portfolio_commitment

    def incomplete_commitment(*, portfolio_id):
        value = real_commitment(portfolio_id=portfolio_id)
        return replace(value, complete=False, discrepancy_codes=("EXIT_QUARANTINED",))

    monkeypatch.setattr(repository, "portfolio_commitment", incomplete_commitment)
    monkeypatch.setattr(
        repository, "list_pending_entry_plans", lambda **kwargs: (_pending(_plan()),)
    )

    class FilledBroker(FakeBootstrapBroker):
        def list_positions(self):
            self.events.append("positions")
            return (AlpacaPaperPosition(
                asset_id="postfill-observation", symbol=symbol, quantity=Decimal(26),
                available_quantity=Decimal(26), side=AlpacaPositionSide.LONG,
                average_entry_price=Decimal("165.43"), current_price=Decimal("166"),
                market_value=Decimal("4316"),
            ),)

    broker = FilledBroker()
    inputs = PostgresPendingPlanInputSource(
        repository=repository, context=CandidateContext(None),
        idle=PostgresPaperReconciliationInputSource(factory=factory, commitments=repository),
    )
    adapter = PostgresPaperPreflightAdapter(
        repository=repository, bootstrap=PaperBootstrapWorkflow(broker), inputs=inputs,
    )
    try:
        for checked_at in (at, at + timedelta(seconds=60)):
            result = adapter.run_preflight(now=checked_at)
            assert result.candidate_plan is None
            assert not result.safe_for_new_entry and not result.reconciliation_clear
            assert "PORTFOLIO_COMMITMENT_INCOMPLETE" in result.reason_codes
            view = PostgresPositionsRepository(factory).latest(now=checked_at)
            assert view.freshness == "FRESH"
            assert view.total == 1 and view.items[0].symbol == symbol
            assert Decimal(view.items[0].quantity) == 26
            with engine.connect() as connection:
                checkpoint = connection.execute(text(
                    "SELECT status,broker_observed_at,discrepancy_codes "
                    "FROM paper_broker_checkpoints WHERE id=:id"
                ), {"id": result.checkpoint_id}).mappings().one()
            assert checkpoint["status"] == "MISMATCH"
            assert checkpoint["broker_observed_at"] == checked_at
            assert "PORTFOLIO_COMMITMENT_SNAPSHOT_MISMATCH" in checkpoint["discrepancy_codes"]
    finally:
        engine.dispose()
