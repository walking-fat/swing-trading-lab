"""Real journal writes and restarted readers for action evidence and compensation."""

import os
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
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

from swing_trading_assistant.brokers import (
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperFill,
    PaperOrderSide,
    PaperOrderType,
)
from swing_trading_assistant.execution import (
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
)
from swing_trading_assistant.execution.exit_evidence import ExitEvidenceAction
from swing_trading_assistant.paper_exit_observation import PostgresPaperExitObservationSource
from swing_trading_assistant.persistence.paper_execution import (
    KNOWN_OPEN_ORDERS_SQL,
    KNOWN_TERMINAL_RECENT_ORDERS_SQL,
    PostgresPaperExecutionRepository,
    _known_open_order_codes,
    _known_terminal_recent_orders_from_rows,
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
@pytest.mark.parametrize("rejected", [False, True, "partial", "mandatory-partial"])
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
            partial = rejected in {"partial", "mandatory-partial"}
            mandatory = rejected == "mandatory-partial"
            if partial:
                evidence = replace(
                    transition.commands[0].action_evidence,
                    action=(
                        ExitEvidenceAction.MANDATORY_EXIT
                        if mandatory
                        else ExitEvidenceAction.TRADE_TARGET
                    ),
                    trade_at=NOW,
                    last_trade=Decimal("110"),
                )
                transition = _transition(
                    plan,
                    quantity=5 if mandatory else 2,
                    release=5 if mandatory else 2,
                    maximum_aggregate=5,
                    kind=PaperExitCommandKind.TIME_EXIT
                    if mandatory
                    else PaperExitCommandKind.FIRST_REDUCTION,
                )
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
                    pending_full_exit_kind=transition.exit.pending_full_exit_kind,
                    pending_full_exit_quantity=transition.exit.pending_full_exit_quantity,
                    last_observed_at=NOW,
                ),
            )
            if partial:
                observed = []
                submit = broker.submit_order
                refresh = refresher.refresh_action_facts

                def unknown_then_partial(request):
                    if request.order_type is PaperOrderType.MARKET and not any(
                        o.order_type == "market" for o in observed
                    ):
                        broker.submissions.append(request)
                        order = replace(
                            _submitted(request), status="canceled", filled_quantity=Decimal(1)
                        )
                        observed.append(order)
                        broker.lookup_orders[order.client_order_id] = order
                        raise AlpacaPaperAmbiguousSubmission("response lost")
                    order = submit(request)
                    observed.append(order)
                    broker.canceled_orders[order.broker_order_id] = order
                    return order

                def current_capacity(**kwargs):
                    snapshot, quote = refresh(**kwargs)
                    current_orders = tuple(
                        replace(o, status="canceled")
                        if o.broker_order_id in broker.cancel_calls
                        else o
                        for o in observed
                    )
                    stops = tuple(
                        o
                        for o in current_orders
                        if o.order_type == "stop" and o.status != "canceled"
                    )
                    filled = sum(
                        int(o.filled_quantity) for o in observed if o.order_type == "market"
                    )
                    if broker.cancel_calls:
                        protected = sum(int(o.quantity) for o in stops)
                        snapshot = replace(
                            snapshot,
                            protective_orders=stops,
                            recent_orders=(*snapshot.recent_orders, *current_orders),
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
            if partial:
                # Use the real production assembler, not a fabricated refreshed
                # snapshot, throughout the real journal/HTTP-outcome workflow.
                from test_paper_exit_observation import Broker as SourceBroker
                from test_paper_exit_observation import _order

                wire = SourceBroker(plan)
                entry = _order(
                    broker_id="entry-wire",
                    client_id=initial.entry_client_order_id,
                    side=PaperOrderSide.BUY,
                    quantity="5",
                    filled="5",
                    order_type="limit",
                    time_in_force="day",
                    status="filled",
                    limit="100",
                )

                def wire_snapshot():
                    return refresher.refresh_action_facts()[0]

                wire.list_orders = lambda **kwargs: (entry, *wire_snapshot().recent_orders)
                wire.list_positions = lambda: (
                    replace(
                        wire.positions[0],
                        quantity=Decimal(wire_snapshot().position_quantity),
                        available_quantity=Decimal(wire_snapshot().available_long_quantity),
                    ),
                )
                wire.clock = lambda: {"is_open": True, "timestamp": NOW.isoformat()}

                def wire_fills(**kwargs):
                    rows = []
                    cumulative = 0
                    for fill in initial.frozen_entry_fills:
                        cumulative += fill.quantity
                        rows.append(
                            AlpacaPaperFill(
                                fill.fill_id,
                                entry.broker_order_id,
                                plan.symbol,
                                PaperOrderSide.BUY,
                                Decimal(fill.quantity),
                                fill.price,
                                Decimal(cumulative),
                                Decimal(5 - cumulative),
                                fill.filled_at,
                                "filled" if cumulative == 5 else "partially_filled",
                            )
                        )
                    for order in observed:
                        if order.filled_quantity:
                            rows.append(
                                AlpacaPaperFill(
                                    "real-partial-fill",
                                    order.broker_order_id,
                                    plan.symbol,
                                    PaperOrderSide.SELL,
                                    Decimal(1),
                                    Decimal(110),
                                    Decimal(1),
                                    order.quantity - 1,
                                    NOW,
                                    "partially_filled",
                                )
                            )
                    return tuple(f for f in rows if f.broker_order_id == kwargs["broker_order_id"])

                wire.list_fill_activities = wire_fills
                real_source = PostgresPaperExitObservationSource(
                    factory,
                    wire,
                    SimpleNamespace(
                        exit_snapshot=lambda symbol: refresher.refresh_action_facts()[1]
                    ),
                    None,
                    None,
                    clock=lambda: NOW,
                    action_specific_evidence_enabled=True,
                )
                workflow._action_refresher = real_source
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
                assert len(evidence) == (3 if mandatory else 4 if partial else 3 if rejected else 2)
                if partial:
                    assert result.exit.first_reduction_filled_quantity == (0 if mandatory else 1)
                    assert [r.quantity for r in broker.submissions] == (
                        [5, 4] if mandatory else [3, 2, 1]
                    )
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
                portfolio_id = session.execute(
                    text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")
                ).scalar_one()
                bounds = dict(
                    portfolio_id=portfolio_id,
                    observed_after=NOW - timedelta(days=1),
                    observed_through=NOW,
                    row_limit=501,
                )
                terminal_rows = [
                    row
                    for row in session.execute(
                        text(KNOWN_TERMINAL_RECENT_ORDERS_SQL), bounds
                    ).mappings()
                    if row["purpose"].startswith("EXIT_SUBMIT_")
                ]
                known = _known_terminal_recent_orders_from_rows(
                    portfolio_id=portfolio_id,
                    observed_after=bounds["observed_after"],
                    observed_through=NOW,
                    limit=500,
                    rows=terminal_rows,
                )
                assert known.complete, known.discrepancy_codes
                assert bool(known.client_order_ids) is partial
                for original_row in terminal_rows:
                    if original_row["latest_attempt_event"] != "ABANDONED":
                        continue
                    for tamper in ("unknown", "missing_boundary", "corrupt_request"):
                        changed = deepcopy(dict(original_row))
                        if tamper == "unknown":
                            changed["latest_attempt_event"] = "UNKNOWN"
                        elif tamper == "missing_boundary":
                            changed["latest_attempt_data"].pop("boundary", None)
                        else:
                            changed["attempt_request_hash"] = "0" * 64
                        changed["latest_attempt_hash"] = canonical_hash(
                            {
                                "attempt_id": changed["attempt_id"],
                                "event_type": changed["latest_attempt_event"],
                                "data": changed["latest_attempt_data"],
                            }
                        )
                        unverified = _known_terminal_recent_orders_from_rows(
                            portfolio_id=portfolio_id,
                            observed_after=bounds["observed_after"],
                            observed_through=NOW,
                            limit=500,
                            rows=[changed],
                        )
                        assert not unverified.complete, tamper
                for row in session.execute(text(KNOWN_OPEN_ORDERS_SQL), bounds).mappings():
                    if row["purpose"].startswith("EXIT_SUBMIT_"):
                        assert not _known_open_order_codes(row), _known_open_order_codes(row)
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
            if partial and not mandatory:
                from test_exit_action_domain import evidence_observation

                from swing_trading_assistant.execution.paper_exit import apply_exit_observation

                now = NOW + timedelta(seconds=2)
                observation = evidence_observation(
                    ExitEvidenceAction.BROKER_RECONCILIATION,
                    None,
                    runner_stop_id=result.exit.pending_command_id,
                )
                observation = replace(
                    observation,
                    setup_key=plan.setup_key,
                    plan_decision_hash=plan.decision_hash,
                    entry_client_order_id=initial.entry_client_order_id,
                    entry_fills=initial.frozen_entry_fills,
                    broker_position_quantity=4,
                    aggregate_open_sell_quantity=4,
                    confirmed_protective_quantity=4,
                    first_reduction_filled_quantity=1,
                    action_evidence=replace(
                        observation.action_evidence, plan_decision_hash=plan.decision_hash
                    ),
                )
                confirmed = apply_exit_observation(result.exit, plan, observation)
                assert confirmed.exit.phase is PaperExitPhase.INITIAL_PROTECTION
                journal.journal_transition(
                    plan=plan, transition=confirmed, actions=(), recorded_at=now
                )
                now += timedelta(seconds=1)
                obligation = replace(
                    observation,
                    observed_at=now,
                    broker_observed_at=now,
                    mandatory_event_exit_due=True,
                    runner_stop_client_order_id=None,
                    action_evidence=replace(
                        observation.action_evidence,
                        action=ExitEvidenceAction.MANDATORY_EXIT,
                        evaluated_at=now,
                        broker_observed_at=now,
                        quote_at=now,
                    ),
                )
                mandatory_transition = apply_exit_observation(confirmed.exit, plan, obligation)
                assert len(mandatory_transition.commands) == 1, (
                    mandatory_transition.discrepancy_codes
                )
                workflow._clock = lambda: now
                real_source._clock = lambda: now
                wire.clock = lambda: {"is_open": True, "timestamp": now.isoformat()}
                current = real_source.refresh_action_facts(plan=plan, exit=confirmed.exit, now=now)
                assert current is not None and len(current[0].protective_orders) == 2
                followup = workflow.apply(
                    plan=plan,
                    previous_exit=confirmed.exit,
                    transition=mandatory_transition,
                    broker_snapshot=current[0],
                    gates=PaperExitApplicationGates(True, True),
                    now=now,
                )
                assert followup.status is ExitApplicationStatus.APPLIED, followup.discrepancy_codes
                assert broker.submissions[-1].order_type is PaperOrderType.MARKET
                assert broker.submissions[-1].quantity == 4
                assert len(broker.cancel_calls) == 3  # Original + both restored protective legs.
            outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_ps_078_real_journal_rejects_unstamped_quarantine_and_cycle_blocks_instead():
    """The 13:32:08Z PersistenceConflict: a quarantine without a newer observation."""
    from swing_trading_assistant.persistence.paper_execution import PersistenceConflict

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
                    "decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional",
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
            journal = PostgresPaperExitJournal(factory)
            journaled = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=40))
            journal.journal_transition(
                plan=plan,
                transition=PaperExitTransition(journaled),
                actions=(),
                recorded_at=NOW - timedelta(seconds=40),
            )
            unstamped = PaperExitTransition(
                replace(
                    journaled,
                    phase=PaperExitPhase.QUARANTINED,
                    discrepancy_codes=("UNPROTECTED_POSITION",),
                ),
                discrepancy_codes=("UNPROTECTED_POSITION",),
            )
            with factory.begin() as session:
                before = _latest_exit_event(session, plan_id)
            # Root cause: the journal can never record this quarantine.
            with pytest.raises(PersistenceConflict, match="advance monotonically"):
                journal.journal_transition(
                    plan=plan, transition=unstamped, actions=(), recorded_at=NOW,
                )
            workflow = PaperExitApplicationWorkflow(
                journal=journal, broker=SimpleNamespace(), clock=lambda: NOW
            )
            result = workflow.apply(
                plan=plan,
                previous_exit=journaled,
                transition=unstamped,
                broker_snapshot=_snapshot(),
                gates=PaperExitApplicationGates(True, True),
                now=NOW,
            )
            assert result.status is ExitApplicationStatus.BLOCKED
            assert result.exit == journaled
            assert "UNPROTECTED_POSITION" in result.discrepancy_codes
            assert "EXIT_DISCREPANCY_NOT_RECORDED" in result.discrepancy_codes
            # PS-086: a later cycle with the same discrepancy adds no second row.
            again = workflow.apply(
                plan=plan,
                previous_exit=journaled,
                transition=unstamped,
                broker_snapshot=_snapshot(observed_at=NOW + timedelta(seconds=30)),
                gates=PaperExitApplicationGates(True, True),
                now=NOW + timedelta(seconds=30),
            )
            assert again.discrepancy_codes == result.discrepancy_codes
            assert "EXIT_DISCREPANCY_AUDIT_FAILED" not in result.discrepancy_codes
            with factory.begin() as session:
                after = _latest_exit_event(session, plan_id)
                audits = (
                    session.execute(
                        text(
                            "SELECT entity_id, actor, event_data, occurred_at FROM audit_events "
                            "WHERE action = 'EXIT_DISCREPANCY_NOT_RECORDED'"
                        )
                    )
                    .mappings()
                    .all()
                )
            assert after is not None and before is not None
            assert after["event_version"] == before["event_version"]
            assert after["phase"] == "INITIAL_PROTECTION"
            assert len(audits) == 1
            (audit,) = audits
            assert audit["entity_id"] == plan_id
            assert audit["occurred_at"] == NOW  # First detection is kept.
            assert audit["event_data"]["discrepancy_codes"] == sorted(
                set(result.discrepancy_codes) - {"EXIT_DISCREPANCY_NOT_RECORDED"}
            )
            assert audit["event_data"]["journaled_exit_hash"] == before["exit_hash"]
            outer.rollback()
    finally:
        engine.dispose()
