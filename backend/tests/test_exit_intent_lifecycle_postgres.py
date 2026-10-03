"""Real-journal intent lifecycle of exit actions (PS-085, PS-087)."""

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


def _replace_setup(factory):
    from test_exit_stop_replace import ReplaceBroker

    plan, plan_id, _ = seed_active_plan(factory)
    journal = PostgresPaperExitJournal(factory)
    initial = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=1))
    journal.journal_transition(
        plan=plan,
        transition=PaperExitTransition(initial),
        actions=(),
        recorded_at=NOW - timedelta(seconds=1),
    )
    broker = ReplaceBroker([])
    broker.orders[_protective().broker_order_id] = _protective()
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: NOW, stop_replace_enabled=True
    )
    return plan, plan_id, journal, broker, workflow, initial


def _attempt_events(session, plan_id):
    return [
        row[0]
        for row in session.execute(
            text(
                "SELECT event.event_type FROM paper_order_attempt_events event "
                "JOIN paper_order_attempts attempt ON attempt.id = event.attempt_id "
                "JOIN order_intents intent ON intent.id = attempt.order_intent_id "
                "WHERE intent.trade_plan_id = :plan "
                "AND intent.purpose = 'EXIT_REPLACE_STOP_SELL' ORDER BY event.event_sequence"
            ),
            {"plan": plan_id},
        )
    ]


def _known_rows(session, sql):
    portfolio_id = session.execute(
        text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")
    ).scalar_one()
    bounds = dict(
        portfolio_id=portfolio_id,
        observed_after=NOW - timedelta(days=1),
        observed_through=NOW + timedelta(minutes=1),
        row_limit=501,
    )
    rows = [
        row
        for row in session.execute(text(sql), bounds).mappings()
        if row["purpose"] == "EXIT_REPLACE_STOP_SELL"
    ]
    return portfolio_id, bounds, rows


def test_ps_087_real_journal_owns_the_replacement_and_reconciles_it():
    from test_exit_stop_replace import NEW_STOP_ID

    from swing_trading_assistant.persistence.paper_execution import (
        KNOWN_OPEN_ORDERS_SQL,
        _known_open_order_codes,
    )

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            plan, plan_id, journal, broker, workflow, initial = _replace_setup(factory)
            result = workflow.apply(
                plan=plan,
                previous_exit=initial,
                transition=runner_transition(plan, initial),
                broker_snapshot=_snapshot(recent_orders=(_protective(),)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
            assert broker.cancel_calls == [] and broker.submissions == []
            # The old order reads back `replaced`; its own intent ends CANCELED.
            journal.record_broker_observation(
                broker_order=broker.orders[_protective().broker_order_id],
                observed_at=NOW + timedelta(seconds=1),
            )
            with factory.begin() as session:
                assert _attempt_events(session, plan_id) == ["SENT", "ACKNOWLEDGED"]
                (replace_intent,) = intent_states(
                    session, plan_id=plan_id, purpose="EXIT_REPLACE_STOP_SELL"
                )
                (protective,) = intent_states(
                    session, plan_id=plan_id, purpose="ENSURE_PROTECTIVE_STOP"
                )
                assert [s for s, _ in replace_intent][-1] == "SUBMITTING"  # Working stop.
                assert [s for s, _ in protective] == ["ACKNOWLEDGED", "CANCELED"]
                owners = session.execute(
                    text(
                        "SELECT intent.purpose FROM paper_order_observations observation "
                        "JOIN order_intents intent ON intent.id = observation.order_intent_id "
                        "WHERE observation.broker_order_id = :id"
                    ),
                    {"id": NEW_STOP_ID},
                ).scalars().all()
                assert set(owners) == {"EXIT_REPLACE_STOP_SELL"}
                _, _, rows = _known_rows(session, KNOWN_OPEN_ORDERS_SQL)
                assert len(rows) == 1
                assert _known_open_order_codes(rows[0]) == ()
                assert rows[0]["broker_order_id"] == NEW_STOP_ID
            outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.parametrize("replacement_created", [False, True])
def test_ps_087_rejected_replace_ends_terminal_and_reconciles(replacement_created):
    from test_exit_stop_replace import NEW_STOP_ID
    from test_paper_exit_application_workflow import _submitted

    from swing_trading_assistant.persistence.paper_execution import (
        KNOWN_OPEN_ORDERS_SQL,
        KNOWN_TERMINAL_RECENT_ORDERS_SQL,
        _known_terminal_recent_orders_from_rows,
    )
    from swing_trading_assistant.persistence.paper_exit import _dispatches_for_event

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            plan, plan_id, journal, broker, workflow, initial = _replace_setup(factory)
            broker.mode = "reject"
            result = workflow.apply(
                plan=plan,
                previous_exit=initial,
                transition=runner_transition(plan, initial),
                broker_snapshot=_snapshot(recent_orders=(_protective(),)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert result.status is ExitApplicationStatus.BLOCKED
            assert result.discrepancy_codes == ("EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",)
            assert broker.cancel_calls == [] and broker.submissions == []
            if replacement_created:
                # Alpaca created the replacement, then refused it unfilled.
                ((_, request),) = broker.replace_calls
                journal.record_broker_observation(
                    broker_order=replace(
                        _submitted(request), broker_order_id=NEW_STOP_ID, status="rejected"
                    ),
                    observed_at=NOW + timedelta(seconds=1),
                )
            with factory.begin() as session:
                assert _attempt_events(session, plan_id) == [
                    "SENT", "REJECTED", "EXIT_REPLACE_NOT_APPLIED",
                ]
                (replace_intent,) = intent_states(
                    session, plan_id=plan_id, purpose="EXIT_REPLACE_STOP_SELL"
                )
                assert replace_intent[-1] == ("REJECTED", "EXIT_REPLACE_NOT_APPLIED")
                (protective,) = intent_states(
                    session, plan_id=plan_id, purpose="ENSURE_PROTECTIVE_STOP"
                )
                assert [s for s, _ in protective] == ["ACKNOWLEDGED"]  # Still working.
                latest = session.execute(
                    text(
                        "SELECT id FROM paper_exit_events WHERE trade_plan_id = :plan "
                        "ORDER BY event_version DESC LIMIT 1"
                    ),
                    {"plan": plan_id},
                ).scalar_one()
                (dispatch,) = _dispatches_for_event(session, latest, plan)
                assert not dispatch.should_dispatch and not dispatch.requires_lookup
                _, _, open_rows = _known_rows(session, KNOWN_OPEN_ORDERS_SQL)
                assert open_rows == []
                portfolio_id, bounds, rows = _known_rows(
                    session, KNOWN_TERMINAL_RECENT_ORDERS_SQL
                )
                assert len(rows) == 1
                known = _known_terminal_recent_orders_from_rows(
                    portfolio_id=portfolio_id,
                    observed_after=bounds["observed_after"],
                    observed_through=bounds["observed_through"],
                    limit=500,
                    rows=rows,
                )
                assert known.complete, known.discrepancy_codes
                assert bool(known.client_order_ids) is replacement_created
            outer.rollback()
    finally:
        engine.dispose()


def test_ps_088_refused_replace_is_released_and_retried_with_proof():
    from swing_trading_assistant.brokers import client_order_id_for
    from swing_trading_assistant.persistence.paper_execution import PersistenceConflict

    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            plan, plan_id, journal, broker, workflow, initial = _replace_setup(factory)
            broker.mode = "reject"
            refused = workflow.apply(
                plan=plan,
                previous_exit=initial,
                transition=runner_transition(plan, initial),
                broker_snapshot=_snapshot(recent_orders=(_protective(),)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert refused.discrepancy_codes == ("EXIT_REPLACE_NOT_APPLIED_PRIOR_STOP_KEPT",)
            # Next cycle: restart reads the journal; the refusal is released.
            from swing_trading_assistant.persistence.paper_exit import (
                _dispatches_for_event,
                _hydrate_exit,
                _latest_exit_event,
            )

            pending = runner_transition(plan, initial)
            with factory.begin() as session:
                latest = _latest_exit_event(session, plan_id)
                dispatches = _dispatches_for_event(session, latest["id"], plan)
            assert len(dispatches) == 1 and dispatches[0].replace_not_applied
            later = NOW + timedelta(seconds=30)
            workflow._clock = lambda: later
            released = workflow.recover(
                plan=plan,
                previous_exit=initial,
                transition=pending,
                dispatches=dispatches,
                broker_snapshot=_snapshot(observed_at=later),
                gates=PaperExitApplicationGates(True, True),
                now=later,
            )
            assert released.discrepancy_codes == ("EXIT_REPLACE_REFUSED_1_OF_2",)
            assert released.exit.refused_stop_replaces == (pending.exit.pending_command_id,)
            with factory.begin() as session:
                latest = _latest_exit_event(session, plan_id)
                assert _hydrate_exit(latest["exit_snapshot"], latest["exit_hash"], plan) == (
                    released.exit
                )
            # The retried raise has a fresh identity and replaces again.
            base = runner_transition(plan, initial)
            key = base.commands[0].idempotency_key + ":rr1"
            command = replace(
                base.commands[0], idempotency_key=key, command_id=client_order_id_for(key)
            )
            retry_at = later + timedelta(seconds=30)
            retry = PaperExitTransition(
                replace(
                    released.exit,
                    phase=base.exit.phase,
                    pending_runner_stop=base.exit.pending_runner_stop,
                    pending_command_id=command.command_id,
                    last_observed_at=retry_at,
                ),
                (command,),
            )
            broker.mode = "ok"
            broker.orders[_protective().broker_order_id] = _protective()
            retried = workflow.apply(
                plan=plan,
                previous_exit=released.exit,
                transition=retry,
                broker_snapshot=_snapshot(observed_at=retry_at),
                gates=PaperExitApplicationGates(True, True),
                now=retry_at,
            )
            assert retried.status is ExitApplicationStatus.APPLIED, retried.discrepancy_codes
            assert len(broker.replace_calls) == 2
            assert broker.replace_calls[-1][1].idempotency_key == key
            assert broker.cancel_calls == [] and broker.submissions == []
            # A refusal cannot be recorded for an acknowledged replace.
            forged = replace(
                retry.exit,
                phase=released.exit.phase,
                pending_runner_stop=None,
                pending_command_id=None,
                refused_stop_replaces=(*released.exit.refused_stop_replaces, command.command_id),
                last_observed_at=retry_at + timedelta(seconds=30),
            )
            with pytest.raises(PersistenceConflict, match="not proven"):
                journal.journal_transition(
                    plan=plan,
                    transition=PaperExitTransition(forged),
                    actions=(),
                    recorded_at=retry_at + timedelta(seconds=30),
                )
            outer.rollback()
    finally:
        engine.dispose()


def test_ps_087_migration_admits_the_replace_kind_and_outcome():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            definitions = dict(
                connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname IN ('ck_paper_exit_actions_kind', "
                        "'ck_paper_order_attempt_events_type')"
                    )
                ).all()
            )
        assert "REPLACE_STOP_SELL" in definitions["ck_paper_exit_actions_kind"]
        assert "CANCEL_ORDER" in definitions["ck_paper_exit_actions_kind"]
        assert "EXIT_REPLACE_NOT_APPLIED" in definitions["ck_paper_order_attempt_events_type"]
        assert "ABANDONED" in definitions["ck_paper_order_attempt_events_type"]
    finally:
        engine.dispose()
