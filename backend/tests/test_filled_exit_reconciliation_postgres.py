"""Filled sell intents remain verified terminal evidence, not pending orders."""

import os
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_paper_research_activation import NOW, _seed_baseline, _seed_unsubmitted_plan

from swing_trading_assistant.brokers import AlpacaPaperOrder, PaperOrderSide, client_order_id_for
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    _known_open_orders_from_session,
    _known_terminal_recent_orders_from_session,
    canonical_hash,
    canonical_json,
)
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("purpose", [
    "ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_STOP_SELL", "EXIT_SUBMIT_MARKET_SELL",
])
@pytest.mark.parametrize("status", ["new", "partially_filled", "filled"])
@pytest.mark.parametrize("lineage", ["verified", "sent", "corrupt_hash"])
@pytest.mark.parametrize("old_submission", [False, True])
def test_sell_observation_moves_only_filled_orders_to_terminal_evidence(
    purpose, status, lineage, old_submission,
):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresPaperExecutionRepository(factory)
            portfolio_id = repository.ensure_champion_portfolio(created_at=NOW)
            intent_id, attempt_id = uuid4(), uuid4()
            key = f"test-sell:{uuid4()}"
            client_id = client_order_id_for(key)
            is_stop = purpose != "EXIT_SUBMIT_MARKET_SELL"
            order = AlpacaPaperOrder(
                broker_order_id=str(uuid4()), client_order_id=client_id, symbol="RESEARCHTEST",
                quantity=Decimal(2), filled_quantity=Decimal(
                    2 if status == "filled" else 1 if status == "partially_filled" else 0
                ), side=PaperOrderSide.SELL, order_type="stop" if is_stop else "market",
                time_in_force="gtc" if is_stop else "day", status=status,
                limit_price=None, stop_price=Decimal(95) if is_stop else None,
                submitted_at=(NOW - timedelta(days=10) if old_submission else NOW).isoformat(),
                filled_at=NOW.isoformat() if status == "filled" else None, canceled_at=None,
            )
            if purpose == "ENSURE_PROTECTIVE_STOP":
                snapshot = {
                    "kind": purpose, "idempotency_key": key, "quantity": 2,
                    "maximum_limit_price": None, "broker_order_id": "entry-order",
                    "order_type": "STOP_MARKET", "time_in_force": "GTC", "order_class": None,
                    "protective_stop_price": "95", "lookup_client_order_id": None,
                }
                outcome = {
                    "outcome": "ACKNOWLEDGED", "broker_order_id": order.broker_order_id,
                    "broker_status": status,
                }
            else:
                snapshot = {
                    "action_id": client_id, "kind": purpose.removeprefix("EXIT_"),
                    "command_id": key, "cancel_identity": None,
                    "request": {
                        "symbol": order.symbol, "side": "SELL", "quantity": 2,
                        "order_type": order.order_type, "time_in_force": order.time_in_force,
                        "limit_price": None, "stop_price": "95" if is_stop else None,
                        "idempotency_key": key,
                    },
                }
                outcome = {"broker": "ALPACA_PAPER", "order": {
                    "broker_order_id": order.broker_order_id, "client_order_id": client_id,
                    "symbol": order.symbol, "quantity": 2, "filled_quantity": order.filled_quantity,
                    "side": "sell", "order_type": order.order_type,
                    "time_in_force": order.time_in_force, "status": status,
                    "limit_price": None, "stop_price": order.stop_price,
                }}
            with factory.begin() as session:
                plan_id = _seed_unsubmitted_plan(session, _seed_baseline(session))
                session.execute(text("UPDATE trade_plans SET quantity=2 WHERE id=:id"),
                                {"id": plan_id})
                request_hash = canonical_hash({
                    "trade_plan_id": plan_id, "purpose": purpose,
                    "client_order_id": client_id, "request_snapshot": snapshot,
                })
                session.execute(text("""
                    INSERT INTO order_intents
                    (id,trade_plan_id,purpose,state,idempotency_key,request_snapshot,
                     created_at,updated_at,request_hash,client_order_id)
                    VALUES (:id,:plan,:purpose,'SUBMITTING',:key,CAST(:snapshot AS jsonb),
                            :now,:now,:hash,:client)
                """), {"id": intent_id, "plan": plan_id, "purpose": purpose, "key": key,
                        "snapshot": canonical_json(snapshot), "now": NOW,
                        "hash": request_hash, "client": client_id})
                session.execute(text("""
                    INSERT INTO order_intent_events
                    (id,order_intent_id,event_version,state,reason_code,event_hash,
                     event_data,idempotency_key,occurred_at)
                    VALUES (:id,:intent,1,'SUBMITTING','TEST',:hash,'{}'::jsonb,:key,:now)
                """), {"id": uuid4(), "intent": intent_id, "key": key + ":intent",
                        "now": NOW, "hash": canonical_hash({
                            "intent_id": intent_id, "state": "SUBMITTING", "data": {},
                        })})
                session.execute(text("""
                    INSERT INTO paper_order_attempts
                    (id,order_intent_id,attempt_number,client_order_id,request_hash,
                     request_snapshot,idempotency_key,prepared_at)
                    VALUES (:id,:intent,1,:client,:hash,CAST(:snapshot AS jsonb),:key,:now)
                """), {"id": attempt_id, "intent": intent_id, "client": client_id,
                        "hash": canonical_hash(snapshot), "snapshot": canonical_json(snapshot),
                        "key": key + ":attempt", "now": NOW})
                event_type = "SENT" if lineage == "sent" else "ACKNOWLEDGED"
                event_hash = canonical_hash({
                    "attempt_id": attempt_id, "event_type": event_type, "data": outcome,
                })
                session.execute(text("""
                    INSERT INTO paper_order_attempt_events
                    (id,attempt_id,event_sequence,event_type,event_hash,event_data,
                     idempotency_key,observed_at)
                    VALUES (:id,:attempt,1,:event_type,:hash,CAST(:data AS jsonb),:key,:now)
                """), {"id": uuid4(), "attempt": attempt_id, "key": key + ":ack", "now": NOW,
                        "data": canonical_json(outcome), "event_type": event_type,
                        "hash": "0" * 64 if lineage == "corrupt_hash" else event_hash})
            observed = NOW + timedelta(seconds=1)
            # Exercise the real terminal-intent writer, not a fabricated FILLED row.
            PostgresPaperExitJournal(factory).record_broker_observation(
                broker_order=order, observed_at=observed,
            )
            with factory.begin() as session:
                opened = _known_open_orders_from_session(
                    session, portfolio_id=portfolio_id, observed_through=observed, limit=500,
                )
                terminal = _known_terminal_recent_orders_from_session(
                    session, portfolio_id=portfolio_id, observed_after=NOW - timedelta(days=1),
                    observed_through=observed, limit=500,
                )
                if lineage != "verified":
                    blocked = terminal if status == "filled" else opened
                    assert not blocked.complete
                    assert not blocked.identities
                    assert (
                        "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED" if lineage == "sent"
                        else "RECENT_ORDER_ATTEMPT_HISTORY_INCOMPLETE"
                    ) in blocked.discrepancy_codes
                else:
                    assert opened.complete, opened.discrepancy_codes
                    assert terminal.complete, terminal.discrepancy_codes
                    assert opened.client_order_ids == (() if status == "filled" else (client_id,))
                    assert terminal.client_order_ids == (
                        (client_id,) if status == "filled" and not old_submission else ()
                    )
            outer.rollback()
    finally:
        engine.dispose()
