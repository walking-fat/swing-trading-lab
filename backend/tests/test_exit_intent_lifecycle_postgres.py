"""Real-journal intent lifecycle of exit actions (PS-085)."""

import os
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_paper_exit import _frozen_exit
from test_paper_exit_application_workflow import (
    NOW,
    FakeBroker,
    _plan,
    _protective,
    _snapshot,
    _transition,
)
from test_paper_research_activation import _seed_baseline, _seed_unsubmitted_plan

from swing_trading_assistant.execution import PaperExitCommandKind, PaperExitTransition
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    canonical_hash,
    canonical_json,
)
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL"
)


def seed_active_plan(factory):
    """An ACTIVE AAPL plan whose stored snapshot verifies, plus its protective stop owner."""
    PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
    plan = _plan()
    inputs = {
        k: v
        for k, v in asdict(plan).items()
        if k not in {"decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional"}
    }
    plan = replace(plan, decision_hash=canonical_hash(inputs))
    with factory.begin() as session:
        plan_id = _seed_unsubmitted_plan(session, _seed_baseline(session))
        session.execute(text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'"))
        session.execute(
            text(
                "UPDATE trade_plans SET state='ACTIVE',"
                "decision_snapshot=CAST(:snapshot AS jsonb),"
                "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,"
                "initial_stop=:stop,quantity=:quantity,valid_from=:start,"
                "expires_at=:end,published_at=:start WHERE id=:id"
            ),
            {
                "id": plan_id,
                "snapshot": canonical_json(asdict(plan)),
                "hash": plan.decision_hash,
                "entry": plan.entry_trigger,
                "maximum": plan.maximum_entry,
                "stop": plan.initial_stop,
                "quantity": plan.quantity,
                "start": plan.valid_from,
                "end": plan.expires_at,
            },
        )
        owner = uuid4()
        session.execute(
            text(
                "INSERT INTO order_intents (id,trade_plan_id,purpose,state,idempotency_key,"
                "request_snapshot,created_at,updated_at,request_hash,client_order_id) "
                "VALUES (:id,:plan,'ENSURE_PROTECTIVE_STOP','ACKNOWLEDGED',:key,'{}',"
                ":now,:now,:hash,:client)"
            ),
            {
                "id": owner,
                "plan": plan_id,
                "key": str(owner),
                "now": NOW,
                "hash": canonical_hash({}),
                "client": _protective().client_order_id,
            },
        )
        session.execute(
            text(
                "INSERT INTO order_intent_events (id,order_intent_id,event_version,state,"
                "reason_code,event_hash,event_data,idempotency_key,occurred_at) "
                "VALUES (:id,:owner,1,'ACKNOWLEDGED','TEST',:hash,'{}',:key,:now)"
            ),
            {
                "id": uuid4(),
                "owner": owner,
                "hash": canonical_hash({"intent_id": owner, "state": "ACKNOWLEDGED", "data": {}}),
                "key": str(owner),
                "now": NOW,
            },
        )
    return plan, plan_id, owner


def intent_states(session, *, plan_id, purpose):
    rows = session.execute(
        text(
            "SELECT intent.id, event.state, event.reason_code FROM order_intents intent "
            "JOIN order_intent_events event ON event.order_intent_id = intent.id "
            "WHERE intent.trade_plan_id = :plan AND intent.purpose = :purpose "
            "ORDER BY intent.id, event.event_version"
        ),
        {"plan": plan_id, "purpose": purpose},
    ).all()
    by_intent: dict = {}
    for intent_id, state, reason in rows:
        by_intent.setdefault(intent_id, []).append((state, reason))
    return list(by_intent.values())


def runner_transition(plan, initial):
    transition = _transition(
        plan,
        kind=PaperExitCommandKind.RAISE_RUNNER_STOP,
        quantity=5,
        release=5,
        maximum_aggregate=5,
        stop_price=Decimal("100"),
    )
    return replace(
        transition,
        exit=replace(
            initial,
            phase=transition.exit.phase,
            pending_command_id=transition.exit.pending_command_id,
            pending_runner_stop=transition.exit.pending_runner_stop,
            last_observed_at=NOW,
        ),
    )


def test_ps_085_confirmed_cancel_terminates_its_own_intent_append_only():
    """09-21..10-02: seven EXIT_CANCEL_ORDER intents stayed SUBMITTING forever."""
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            plan, plan_id, owner = seed_active_plan(factory)
            journal = PostgresPaperExitJournal(factory)
            initial = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=1))
            journal.journal_transition(
                plan=plan,
                transition=PaperExitTransition(initial),
                actions=(),
                recorded_at=NOW - timedelta(seconds=1),
            )
            broker = FakeBroker([])
            broker.canceled_orders[_protective().broker_order_id] = _protective()
            result = PaperExitApplicationWorkflow(
                journal=journal, broker=broker, clock=lambda: NOW
            ).apply(
                plan=plan,
                previous_exit=initial,
                transition=runner_transition(plan, initial),
                broker_snapshot=_snapshot(recent_orders=(_protective(),)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
            with factory.begin() as session:
                (cancel,) = intent_states(session, plan_id=plan_id, purpose="EXIT_CANCEL_ORDER")
                (stop,) = intent_states(session, plan_id=plan_id, purpose="EXIT_SUBMIT_STOP_SELL")
                (protective,) = intent_states(
                    session, plan_id=plan_id, purpose="ENSURE_PROTECTIVE_STOP"
                )
            assert [state for state, _ in cancel] == [
                "PROPOSED", "RISK_ACCEPTED", "OUTBOXED", "SUBMITTING", "ACKNOWLEDGED", "CANCELED",
            ]
            assert [reason for _, reason in cancel[-2:]] == ["EXIT_CANCEL_CONFIRMED"] * 2
            # A working stop keeps the established convention: SUBMITTING until a
            # terminal broker fact, then ACKNOWLEDGED -> terminal in one append.
            assert [state for state, _ in stop][-1] == "SUBMITTING"
            assert [state for state, _ in protective] == ["ACKNOWLEDGED", "CANCELED"]
            # Replaying the confirmed outcome appends nothing.
            with factory.begin() as session:
                dispatch = session.execute(
                    text(
                        "SELECT dispatch.id FROM paper_exit_dispatches dispatch "
                        "JOIN order_intents intent ON intent.id = dispatch.order_intent_id "
                        "WHERE intent.purpose = 'EXIT_CANCEL_ORDER'"
                    )
                ).scalar_one()
                from swing_trading_assistant.persistence.paper_exit import (
                    _append_confirmed_cancel_intent_facts,
                )

                _append_confirmed_cancel_intent_facts(
                    session,
                    intent_id=session.execute(
                        text(
                            "SELECT order_intent_id FROM paper_exit_dispatches WHERE id = :id"
                        ),
                        {"id": dispatch},
                    ).scalar_one(),
                    dispatch_id=dispatch,
                    target=None,
                    observed_at=NOW,
                )
            with factory.begin() as session:
                (again,) = intent_states(session, plan_id=plan_id, purpose="EXIT_CANCEL_ORDER")
            assert again == cancel
            outer.rollback()
    finally:
        engine.dispose()
