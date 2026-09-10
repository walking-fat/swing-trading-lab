"""Execute entry-claim SQL on PostgreSQL, not a mocked repository result."""

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from test_paper_research_activation import _seed_checkpoint

from swing_trading_assistant.execution import new_paper_execution
from swing_trading_assistant.persistence.paper_execution import (
    CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
    LIST_CLAIMABLE_ENTRY_PLANS_SQL,
    RECOVERABLE_PAPER_WORK_SQL,
    PersistenceConflict,
    PostgresPaperExecutionRepository,
    _claimable_plan,
    _hydrate_paper_execution,
    _known_open_orders_from_session,
    _known_terminal_recent_orders_from_session,
    _portfolio_commitment_from_session,
    canonical_hash,
)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL"
)
@pytest.mark.parametrize(
    "query", [LIST_CLAIMABLE_ENTRY_PLANS_SQL, CLAIM_TRIGGERED_ENTRY_PLAN_SQL],
    ids=["list", "claim"],
)
def test_entry_query_resolves_checkpoint_columns_on_postgres(query):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    now = datetime(2055, 1, 5, 16, tzinfo=UTC)
    try:
        with engine.connect() as connection, connection.begin():
            rows = connection.execute(text(query), {
                "decision_hash": "0" * 64,
                "checkpoint_id": uuid4(),
                "known_terminal_recent_orders_snapshot_hash": "0" * 64,
                "recent_order_semantic_snapshot_hash": "0" * 64,
                "known_open_orders_snapshot_hash": "0" * 64,
                "portfolio_commitment_snapshot_hash": "0" * 64,
                "now": now,
                "reconciliation_fresh_after": now - timedelta(seconds=60),
                "limit": 1,
            }).all()
            assert rows == []
    finally:
        engine.dispose()


def assert_real_research_plan_claim(database_factory, connection, decision_hash, now):
    """Use the real planner's seeded research plan and rolled-back test database."""
    with database_factory.begin() as session:
        portfolio_id = session.execute(text(
            "SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'"
        )).scalar_one()
        known = _known_terminal_recent_orders_from_session(
            session, portfolio_id=portfolio_id,
            observed_after=now - timedelta(days=1), observed_through=now, limit=500,
        )
        opened = _known_open_orders_from_session(
            session, portfolio_id=portfolio_id, observed_through=now, limit=500,
        )
        commitment = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
        assert known.complete and opened.complete and commitment.complete
        assert not known.identities and not opened.identities and not commitment.positions
        semantic_hash = canonical_hash({
            "broker": "ALPACA_PAPER", "broker_observed_at": now, "orders": (),
        })
        # Append a fixture bound to actual journal evidence; never rewrite a checkpoint.
        _seed_checkpoint(session, now, claim_hashes={
            "known": known.snapshot_hash, "opened": opened.snapshot_hash,
            "commitment": commitment.snapshot_hash, "semantic": semantic_hash,
        })
        checkpoint = session.execute(text(
            "SELECT * FROM paper_broker_checkpoints WHERE broker_observed_at=:now"
        ), {"now": now}).mappings().one()
        rows = session.execute(text(LIST_CLAIMABLE_ENTRY_PLANS_SQL), {
            "now": now, "reconciliation_fresh_after": now - timedelta(seconds=60), "limit": 24,
        }).mappings().all()
        assert len(rows) == 1, session.execute(text(
            "SELECT state,valid_from,expires_at,quantity,maximum_notional FROM trade_plans"
        )).all()
        claimable = _claimable_plan(rows[0])
        assert claimable.decision_hash == decision_hash
        assert rows[0]["checkpoint_portfolio_id"] == portfolio_id

    repository = PostgresPaperExecutionRepository(database_factory)
    request = dict(
        decision_hash=decision_hash, checkpoint_id=checkpoint["id"],
        activation_evidence_hash="a" * 64,
        known_terminal_recent_orders_snapshot_hash=known.snapshot_hash,
        recent_order_semantic_snapshot_hash=semantic_hash,
        known_open_orders_snapshot_hash=opened.snapshot_hash,
        portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
        initial_execution=new_paper_execution(claimable.paper_trade_plan),
        activated_at=now, submission_enabled=True,
    )
    assert repository.claim_triggered_entry_intent(
        **{**request, "submission_enabled": False}
    ) is None
    for change in (
        {"checkpoint_id": uuid4()},
        {"activated_at": now + timedelta(seconds=61)},
        {"known_open_orders_snapshot_hash": "0" * 64},
    ):
        with pytest.raises(PersistenceConflict):
            repository.claim_triggered_entry_intent(**{**request, **change})
    first = repository.claim_triggered_entry_intent(**request)
    assert first is not None and first.created
    replay = repository.claim_triggered_entry_intent(**request)
    assert replay is not None and not replay.created
    assert first.order_intent_id == replay.order_intent_id
    assert connection.execute(text(
        "SELECT count(*) FROM order_intents WHERE trade_plan_id=:id"
    ), {"id": claimable.trade_plan_id}).scalar_one() == 1
    assert connection.execute(text(
        "SELECT state FROM trade_plans WHERE id=:id"
    ), {"id": claimable.trade_plan_id}).scalar_one() == "ACTIVE"
    assert connection.execute(text("SELECT count(*) FROM broker_orders")).scalar_one() == 0
    # Outer rollback fixture cannot begin the reader's standalone read-only
    # transaction. Exercise its actual SQL projection and concrete hydrators.
    recovered_rows = connection.execute(
        text(RECOVERABLE_PAPER_WORK_SQL), {"limit": 100}
    ).mappings().all()
    assert len(recovered_rows) == 1
    row = dict(recovered_rows[0])
    row["checkpoint_id"] = UUID(str(row["checkpoint_id"]))
    assert row["trade_plan_id"] == claimable.trade_plan_id
    assert row["order_intent_id"] == first.order_intent_id
    assert _claimable_plan(row).paper_trade_plan == claimable.paper_trade_plan
    assert _hydrate_paper_execution(
        row["execution_snapshot"], row["execution_hash"], claimable.paper_trade_plan
    ) == new_paper_execution(claimable.paper_trade_plan)
    from test_initial_protection_handoff import assert_postgres_handoff_chain

    assert_postgres_handoff_chain(
        database_factory, connection, claimable.paper_trade_plan, now
    )
