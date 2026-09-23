"""Real journal writes and restarted readers for action evidence and compensation."""

import os
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_exit_action_workflow import setup
from test_paper_exit import _frozen_exit
from test_paper_exit_application_workflow import (
    NOW,
    _plan,
    _protective,
    _snapshot,
    _submitted,
    _transition,
)
from test_paper_research_activation import _seed_baseline, _seed_unsubmitted_plan

from swing_trading_assistant.brokers import AlpacaPaperAmbiguousSubmission, PaperOrderType
from swing_trading_assistant.execution import PaperExitPhase, PaperExitTransition
from swing_trading_assistant.execution.exit_evidence import ExitEvidenceAction
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    canonical_hash,
    canonical_json,
)
from swing_trading_assistant.persistence.paper_exit import (
    PostgresPaperExitJournal,
    _dispatches_for_event,
    _hydrate_exit,
    _hydrate_exit_command,
    _latest_exit_event,
    _verify_exit_event_chain,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    PaperExitApplicationGates,
    PaperExitApplicationWorkflow,
)


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("rejected", [False, True, "partial"])
def test_real_journal_persists_evidence_and_compensation(rejected):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
            plan = _plan()
            inputs = {
                k: v
                for k, v in asdict(plan).items()
                if k
                not in {
                    "decision_hash",
                    "state",
                    "pullback_low",
                    "planned_risk",
                    "maximum_notional",
                }
            }
            plan = replace(plan, decision_hash=canonical_hash(inputs))
            with factory.begin() as session:
                plan_id = _seed_unsubmitted_plan(session, _seed_baseline(session))
                session.execute(
                    text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'")
                )
                session.execute(
                    text(
                        "UPDATE trade_plans SET state='ACTIVE',"
                        "decision_snapshot=CAST(:snapshot AS jsonb),"
                        "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,initial_stop=:stop,"
                        "quantity=:quantity,valid_from=:start,expires_at=:end,"
                        "published_at=:start WHERE id=:id"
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
                key = str(owner)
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
                        "key": key,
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
                        "hash": canonical_hash(
                            {
                                "intent_id": owner,
                                "state": "ACKNOWLEDGED",
                                "data": {},
                            }
                        ),
                        "key": key,
                        "now": NOW,
                    },
                )
            journal = PostgresPaperExitJournal(factory)
            initial = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=1))
            journal.journal_transition(
                plan=plan,
                transition=PaperExitTransition(initial),
                actions=(),
                recorded_at=NOW - timedelta(seconds=1),
            )
            _, transition, _, broker, refresher, _ = setup(plan)
            partial = rejected == "partial"
            if partial:
                evidence = replace(
                    transition.commands[0].action_evidence,
                    action=ExitEvidenceAction.TRADE_TARGET,
                    trade_at=NOW,
                    last_trade=Decimal("110"),
                )
                transition = _transition(plan, quantity=2, release=2, maximum_aggregate=5)
                transition = replace(
                    transition,
                    commands=(replace(transition.commands[0], action_evidence=evidence),),
                )
            transition = replace(
                transition,
                exit=replace(
                    initial,
                    phase=transition.exit.phase,
                    pending_command_id=transition.exit.pending_command_id,
                    pending_runner_stop=transition.exit.pending_runner_stop,
                    first_reduction_quantity=transition.exit.first_reduction_quantity,
                    last_observed_at=NOW,
                ),
            )
            if partial:
                observed = []
                submit = broker.submit_order
                refresh = refresher.refresh_action_facts

                def unknown_then_partial(request):
                    if request.order_type is PaperOrderType.MARKET:
                        broker.submissions.append(request)
                        order = replace(
                            _submitted(request), status="canceled", filled_quantity=Decimal(1)
                        )
                        observed.append(order)
                        broker.lookup_orders[order.client_order_id] = order
                        raise AlpacaPaperAmbiguousSubmission("response lost")
                    order = submit(request)
                    observed.append(order)
                    return order

                def current_capacity(**kwargs):
                    snapshot, quote = refresh(**kwargs)
                    stops = tuple(o for o in observed if o.order_type == "stop")
                    filled = sum(
                        int(o.filled_quantity) for o in observed if o.order_type == "market"
                    )
                    if broker.cancel_calls:
                        protected = sum(int(o.quantity) for o in stops)
                        snapshot = replace(
                            snapshot,
                            protective_orders=stops,
                            recent_orders=(*snapshot.recent_orders, *observed),
                            position_quantity=5 - filled,
                            aggregate_open_sell_quantity=protected,
                            available_long_quantity=5 - filled - protected,
                        )
                    return snapshot, replace(quote, last_trade=Decimal("110"), trade_at=NOW)

                broker.submit_order = unknown_then_partial
                refresher.refresh_action_facts = current_capacity
            elif rejected:
                submit = broker.submit_order

                def once(request):
                    broker.reject_stop = len(broker.submissions) == 0
                    return submit(request)

                broker.submit_order = once
            else:
                refresher.missing_quote_after_cancel = True
            workflow = PaperExitApplicationWorkflow(
                journal=journal, broker=broker, clock=lambda: NOW, action_refresher=refresher
            )
            result = workflow.apply(
                plan=plan,
                previous_exit=initial,
                transition=transition,
                broker_snapshot=_snapshot(recent_orders=(_protective(),)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
            assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
            with factory.begin() as session:
                # Exercise production reader/hash validation inside this rollback
                # transaction; its outer read-only SET cannot nest in a savepoint.
                _verify_exit_event_chain(session, plan_id, plan)
                latest = _latest_exit_event(session, plan_id)
                assert (
                    _hydrate_exit(latest["exit_snapshot"], latest["exit_hash"], plan) == result.exit
                )
                recovered = _dispatches_for_event(session, latest["id"], plan)
                assert len(recovered) == 1
                assert not recovered[0].should_dispatch and not recovered[0].requires_lookup
                command_row = (
                    session.execute(
                        text(
                            "SELECT command_snapshot,command_hash FROM paper_exit_commands "
                            "WHERE exit_event_id=:id"
                        ),
                        {"id": latest["id"]},
                    )
                    .mappings()
                    .one()
                )
                restart_transition = PaperExitTransition(
                    result.exit,
                    (
                        _hydrate_exit_command(
                            command_row["command_snapshot"], command_row["command_hash"]
                        ),
                    ),
                )
                evidence = (
                    session.execute(
                        text(
                            "SELECT evidence_hash,evidence_snapshot FROM paper_exit_action_evidence"
                        )
                    )
                    .mappings()
                    .all()
                )
                assert len(evidence) == (4 if partial else 3 if rejected else 2)
                if partial:
                    assert result.exit.first_reduction_filled_quantity == 1
                    assert [r.quantity for r in broker.submissions] == [3, 2, 1]
                    fact = session.execute(
                        text(
                            "SELECT event_data FROM paper_order_attempt_events "
                            "WHERE event_type='EXIT_TERMINAL_PARTIAL'"
                        )
                    ).scalar_one()
                    assert Decimal(fact["order"]["filled_quantity"]) == 1
                assert all(
                    canonical_hash(row["evidence_snapshot"]) == row["evidence_hash"]
                    for row in evidence
                )
                assert (
                    session.execute(
                        text(
                            "SELECT count(*) FROM paper_order_attempt_events "
                            "WHERE event_type='ABANDONED'"
                        )
                    ).scalar_one()
                    == 1
                )
            count = len(broker.submissions)
            restarted = PaperExitApplicationWorkflow(
                journal=PostgresPaperExitJournal(factory),
                broker=broker,
                clock=lambda: NOW,
                action_refresher=refresher,
            ).recover_action_evidence(
                plan=plan,
                transition=restart_transition,
                dispatches=recovered,
                gates=PaperExitApplicationGates(True, True),
            )
            assert restarted.status is ExitApplicationStatus.APPLIED
            assert len(broker.submissions) == count
            outer.rollback()
    finally:
        engine.dispose()
