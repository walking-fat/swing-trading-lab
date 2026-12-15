"""Execute entry-claim SQL on PostgreSQL, not a mocked repository result."""

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from test_paper_research_activation import _seed_checkpoint

from swing_trading_assistant.execution import new_paper_execution
from swing_trading_assistant.persistence import PostgresChampionRepository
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
    _pending_entry_policy_evidence_from_session,
    _portfolio_commitment_from_session,
    _portfolio_policy_evidence_from_row,
    canonical_hash,
    entry_portfolio_policy_reasons,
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
        # The candidate gate reads exactly the claim's policy evidence.
        candidate_evidence = _pending_entry_policy_evidence_from_session(
            session, decision_hash=decision_hash
        )
        assert candidate_evidence is not None
        assert candidate_evidence == _portfolio_policy_evidence_from_row(
            session, row=rows[0], plan=claimable.paper_trade_plan
        )
        assert entry_portfolio_policy_reasons(
            plan=claimable.paper_trade_plan,
            commitment=commitment,
            candidate_policy_evidence=candidate_evidence,
        ) == ()

    _assert_daily_entry_sql_windows(database_factory, claimable.paper_trade_plan, {
        "known": known.snapshot_hash, "opened": opened.snapshot_hash,
        "commitment": commitment.snapshot_hash, "semantic": semantic_hash,
    })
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
    with database_factory.begin() as session:
        # Now ACTIVE: no longer a pending candidate for the policy gate.
        assert _pending_entry_policy_evidence_from_session(
            session, decision_hash=decision_hash
        ) is None
    # The planner sees the now-ACTIVE plan's symbol and will not publish it again.
    assert PostgresChampionRepository(database_factory).active_champion_plan_symbols() == (
        frozenset({claimable.paper_trade_plan.symbol})
    )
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
    from test_unsent_entry_reservation import assert_unsent_reservation_recovery

    with connection.begin_nested() as reservation_rollback:
        assert_unsent_reservation_recovery(
            database_factory, claimable.paper_trade_plan, portfolio_id, now,
        )
        reservation_rollback.rollback()
    from test_unsent_entry_abandonment import assert_postgres_ps107_unsent_entry_abandonment

    with connection.begin_nested() as ps107_rollback:
        assert_postgres_ps107_unsent_entry_abandonment(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        ps107_rollback.rollback()
    from test_w47_kill_entries_postgres import assert_postgres_w47_kill_entries

    with connection.begin_nested() as w47_rollback:
        assert_postgres_w47_kill_entries(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        w47_rollback.rollback()
    from test_entry_fill_protection import (
        assert_postgres_pre_exit_protection_known_through_cycle_start,
    )

    with connection.begin_nested() as protection_rollback:
        assert_postgres_pre_exit_protection_known_through_cycle_start(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        protection_rollback.rollback()
    from test_ps101_quarantined_partial_entry import (
        assert_postgres_ps101_quarantined_partial_entry,
    )

    with connection.begin_nested() as ps101_rollback:
        assert_postgres_ps101_quarantined_partial_entry(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        ps101_rollback.rollback()
    from test_ps106_terminal_then_quarantine import (
        assert_postgres_ps106_terminal_then_quarantine,
    )

    with connection.begin_nested() as ps106_rollback:
        assert_postgres_ps106_terminal_then_quarantine(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        ps106_rollback.rollback()
    from test_ps102_rejected_entry_stop_resolution import (
        assert_postgres_ps102_rejected_entry_stop,
    )

    with connection.begin_nested() as ps102_rollback:
        assert_postgres_ps102_rejected_entry_stop(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        ps102_rollback.rollback()
    from test_ps103_quarantined_entry_known_terminal import (
        assert_postgres_ps103_quarantined_entry_known_terminal,
    )

    with connection.begin_nested() as ps103_rollback:
        assert_postgres_ps103_quarantined_entry_known_terminal(
            database_factory, connection, claimable.paper_trade_plan, portfolio_id, now,
        )
        ps103_rollback.rollback()
    from test_initial_protection_handoff import assert_postgres_handoff_chain

    assert_postgres_handoff_chain(
        database_factory, connection, claimable.paper_trade_plan, now
    )
    _assert_postgres_filled_entry_reconciliation(
        database_factory, claimable.paper_trade_plan, portfolio_id, now
    )
    from test_portfolio_commitment_versions_postgres import assert_versioned_commitment

    assert_versioned_commitment(
        database_factory, connection, claimable.paper_trade_plan, portfolio_id, now
    )


def _assert_postgres_filled_entry_reconciliation(factory, plan, portfolio_id, now):
    """PS-063: current claim writer→attempt→fill journal→known-order verifier."""
    from decimal import Decimal

    from swing_trading_assistant.brokers import AlpacaPaperOrder, PaperOrderSide
    from swing_trading_assistant.execution import (
        BrokerOrderObservation,
        BrokerOrderStatus,
        EligibilityOutcome,
        EligibilityReview,
        apply_broker_observation,
        request_submission,
    )
    from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal
    from swing_trading_assistant.workflows.paper_execution import DispatchOutcome

    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ())
    )
    journal = PostgresPaperExecutionJournal(factory)
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    filled_at = now + timedelta(seconds=1)
    order = AlpacaPaperOrder(
        broker_order_id=str(uuid4()), client_order_id=requested.execution.client_order_id,
        symbol=plan.symbol, quantity=Decimal(plan.quantity), filled_quantity=Decimal(plan.quantity),
        side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status="filled",
        limit_price=plan.maximum_entry, stop_price=None, submitted_at=now.isoformat(),
        filled_at=filled_at.isoformat(), canceled_at=None,
    )
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=order, recorded_at=filled_at,
    )
    filled = apply_broker_observation(requested.execution, plan, BrokerOrderObservation(
        broker_order_id=order.broker_order_id, client_order_id=order.client_order_id,
        symbol=plan.symbol, side="BUY", requested_quantity=plan.quantity,
        limit_price=plan.maximum_entry, status=BrokerOrderStatus.FILLED,
        cumulative_filled_quantity=plan.quantity, observed_at=filled_at,
    ))
    assert not filled.discrepancy_codes
    journal.journal_transition(
        plan=plan, transition=filled, broker_order=order, recorded_at=filled_at,
    )
    # Reuse the fixture's transaction; the production public reader creates its
    # own read-only transaction before calling this exact query/verifier.
    with factory.begin() as session:
        known = _known_terminal_recent_orders_from_session(
            session, portfolio_id=portfolio_id, observed_after=now - timedelta(days=1),
            observed_through=filled_at, limit=500,
        )
    assert known.complete, known.discrepancy_codes
    assert known.client_order_ids == (order.client_order_id,)
    assert known.identities[0].filled_quantity == plan.quantity


def _assert_daily_entry_sql_windows(factory, plan, hashes):
    """Current planner artifacts + fresh checkpoints: only the window gate differs."""
    from zoneinfo import ZoneInfo

    local = plan.valid_from.astimezone(ZoneInfo("America/New_York"))
    second = plan.expires_at.astimezone(ZoneInfo("America/New_York"))
    for at, calendar_change, eligible in (
        (local.replace(hour=15, minute=44, second=59), None, True),
        (local.replace(hour=15, minute=45), None, False),
        (local.replace(hour=15, minute=50), None, False),
        (second.replace(hour=9, minute=35), None, False),
        (second.replace(hour=9, minute=45), None, True),
        (local.replace(hour=13, minute=0), "early_close", False),
        (local.replace(hour=12, minute=59, second=59), "early_close", True),
        (second.replace(hour=10, minute=0), "missing", False),
    ):
        with factory() as session:
            # Each independent fixture mutation is discarded, not committed.
            transaction = session.begin_nested()
            try:
                _seed_checkpoint(session, at, claim_hashes=hashes)
                checkpoint_id = session.execute(text(
                    "SELECT id FROM paper_broker_checkpoints WHERE broker_observed_at=:now"
                ), {"now": at}).scalar_one()
                if calendar_change == "early_close":
                    session.execute(text(
                        "UPDATE market_sessions SET close_at=:close WHERE session_date=:day"
                    ), {"day": at.date(), "close": at.replace(hour=13, minute=0, second=0)})
                elif calendar_change == "missing":
                    session.execute(text(
                        "DELETE FROM market_sessions WHERE session_date=:day"
                    ), {"day": at.date()})
                params = {
                    "now": at, "reconciliation_fresh_after": at - timedelta(seconds=60),
                    "decision_hash": plan.decision_hash, "checkpoint_id": checkpoint_id,
                    "known_terminal_recent_orders_snapshot_hash": hashes["known"],
                    "known_open_orders_snapshot_hash": hashes["opened"],
                    "portfolio_commitment_snapshot_hash": hashes["commitment"],
                    "recent_order_semantic_snapshot_hash": hashes["semantic"], "limit": 24,
                }
                for sql in (LIST_CLAIMABLE_ENTRY_PLANS_SQL, CLAIM_TRIGGERED_ENTRY_PLAN_SQL):
                    # Negative control reproduces the installed SQL: the same
                    # otherwise-eligible real plan passes when this gate is absent.
                    begin = sql.index("  AND EXISTS (\n    SELECT 1 FROM market_sessions")
                    finish = sql.index("  AND NOT EXISTS", begin)
                    old_sql = sql[:begin] + sql[finish:]
                    assert len(session.execute(text(old_sql), params).all()) == 1
                    assert bool(session.execute(text(sql), params).all()) is eligible
            finally:
                transaction.rollback()
