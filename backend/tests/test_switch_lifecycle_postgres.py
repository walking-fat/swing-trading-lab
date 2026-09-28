"""Real PostgreSQL flat-switch regressions; no production data or broker writes."""

import os
from dataclasses import asdict, replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_paper_exit import _frozen_exit
from test_paper_exit_application_workflow import NOW, _plan
from test_paper_research_activation import _seed_baseline, _seed_checkpoint, _seed_unsubmitted_plan

from swing_trading_assistant.execution import PaperExitPhase, new_paper_exit
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    canonical_hash,
    canonical_json,
)
from swing_trading_assistant.persistence.paper_exit import _insert_exit_event
from swing_trading_assistant.strategy.promotion import _switch_safety_reasons

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)


@pytest.mark.parametrize(
    "case",
    [
        "closed",
        "open_snapshot",
        "partial",
        "unknown",
        "queued",
        "active",
        "missing_exit",
        "bad_hash",
        "pending_command",
        "stale",
        "future",
        "incomplete",
        "open_orders",
        "snapshot_mismatch",
        "expected_positions",
        "legacy_positions",
        "entry_dispatch",
        "exit_dispatch",
        "incomplete_fills",
    ],
)
def test_switch_lifecycle(case):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
            with factory.begin() as s:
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
                plan_id = _seed_unsubmitted_plan(s, _seed_baseline(s))
                s.execute(text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'"))
                s.execute(
                    text(
                        'UPDATE trade_plans SET state=:state,decision_snapshot=CAST(:snap AS '
                        'jsonb),'
                        'decision_hash=:hash,entry_trigger=:entry,maximum_ent'
                        'ry=:maximum,initial_stop=:stop,'
                        'quantity=:quantity,valid_from=:start,expires_at=:end'
                        ',published_at=:start WHERE id=:id'
                    ),
                    {
                        "id": plan_id,
                        "state": "ACTIVE" if case == "active" else "CLOSED",
                        "snap": canonical_json(asdict(plan)),
                        "hash": plan.decision_hash,
                        "entry": plan.entry_trigger,
                        "maximum": plan.maximum_entry,
                        "stop": plan.initial_stop,
                        "quantity": plan.quantity,
                        "start": plan.valid_from,
                        "end": plan.expires_at,
                    },
                )
                initial = new_paper_exit(plan)
                state = {
                    "partial": "PARTIALLY_FILLED",
                    "unknown": "UNKNOWN",
                    "queued": "SUBMITTING",
                }.get(case, "FILLED")
                intent = uuid4()
                s.execute(
                    text(
                        "INSERT INTO order_intents (id,trade_plan_id,purpose,state,idempotency_key,"
                        "request_snapshot,created_at,updated_at,request_hash,client_order_id) "
                        "VALUES (:id,:plan,'ENTRY',:state,:key,'{}',:now,:now,:hash,:client)"
                    ),
                    {
                        "id": intent,
                        "plan": plan_id,
                        "state": state,
                        "key": str(intent),
                        "now": NOW,
                        "hash": canonical_hash({}),
                        "client": initial.entry_client_order_id,
                    },
                )
                if case != "missing_exit":
                    _insert_exit_event(
                        s,
                        plan_id=plan_id,
                        exit=initial,
                        previous_exit_hash=None,
                        commands=(),
                        actions=(),
                        discrepancy_codes=(),
                        version=1,
                        occurred_at=NOW,
                    )
                    closed = replace(
                        initial if case == "incomplete_fills" else _frozen_exit(plan),
                        phase=PaperExitPhase.CLOSED,
                        last_broker_position_quantity=0,
                        last_observed_at=NOW,
                    )
                    _insert_exit_event(
                        s,
                        plan_id=plan_id,
                        exit=closed,
                        previous_exit_hash=canonical_hash(
                            __import__(
                                "swing_trading_assistant.persistence.paper_exit",
                                fromlist=["_exit_snapshot"],
                            )._exit_snapshot(initial)
                        ),
                        commands=(),
                        actions=(),
                        discrepancy_codes=(),
                        version=2,
                        occurred_at=NOW,
                    )
                observed = NOW + timedelta(seconds=1)
                _seed_checkpoint(s, observed)
                # Temporary copies permit deliberate corrupt/stale fixture evidence
                # without ever disabling or modifying immutable production triggers.
                for table in (
                    "paper_broker_checkpoints",
                    "paper_position_snapshots",
                    "paper_exit_events",
                ):
                    s.execute(
                        text(
                            f"CREATE TEMP TABLE {table} ON COMMIT DROP "
                            f"AS SELECT * FROM public.{table}"
                        )
                    )
                if case == "stale":
                    observed += timedelta(minutes=11)
                elif case == "future":
                    observed -= timedelta(seconds=2)
                elif case == "incomplete":
                    s.execute(
                        text("UPDATE paper_broker_checkpoints SET open_orders_complete=false")
                    )
                elif case == "open_orders":
                    s.execute(
                        text(
                            'UPDATE paper_broker_checkpoints SET '
                            'open_order_client_ids=\'["unknown"]\''
                        )
                    )
                elif case == "snapshot_mismatch":
                    s.execute(
                        text(
                            'UPDATE paper_position_snapshots SET '
                            "broker_observed_at=broker_observed_at-interval '1 second'"
                        )
                    )
                elif case == "expected_positions":
                    s.execute(
                        text(
                            'UPDATE paper_broker_checkpoints SET '
                            'expected_positions=\'{"AAPL":"5"}\''
                        )
                    )
                elif case == "bad_hash":
                    s.execute(
                        text("UPDATE paper_exit_events SET exit_hash=:hash WHERE event_version=2"),
                        {"hash": "0" * 64},
                    )
                elif case == "pending_command":
                    s.execute(
                        text(
                            'UPDATE paper_exit_events SET '
                            "exit_snapshot=jsonb_set(exit_snapshot,'{pending_comm"
                            'and_id}\',\'"pending"\') WHERE event_version=2'
                        )
                    )
                elif case == "open_snapshot":
                    s.execute(
                        text(
                            'INSERT INTO paper_position_snapshot_items '
                            '(id,snapshot_id,instrument_id,quantity,average_entry'
                            ',available_quantity) SELECT :id,snapshot.id,instrume'
                            'nt.id,5,100,5 FROM paper_position_snapshots snapshot'
                            ' CROSS JOIN instruments instrument WHERE instrument.'
                            "symbol='AAPL'"
                        ),
                        {"id": uuid4()},
                    )
                elif case == "legacy_positions":
                    # Query a typed shadow relation; the legacy table is deliberately
                    # independent of the authoritative checkpoint in this regression.
                    s.execute(
                        text(
                            'CREATE TEMP TABLE positions (portfolio_id uuid, quantity numeric) '
                            'ON COMMIT DROP'
                        )
                    )
                    s.execute(
                        text(
                            'INSERT INTO positions SELECT id,5 FROM portfolios WHERE '
                            "portfolio_key='CHAMPION_PAPER'"
                        )
                    )
                if case in {"entry_dispatch", "exit_dispatch"}:
                    for table in (
                        "paper_dispatches",
                        "paper_exit_dispatches",
                        "paper_exit_commands",
                        "paper_exit_actions",
                        "paper_order_attempts",
                        "outbox_actions",
                    ):
                        s.execute(
                            text(
                                f"CREATE TEMP TABLE {table} ON COMMIT DROP "
                                f"AS SELECT * FROM public.{table}"
                            )
                        )
                    attempt, outbox, command, action = (uuid4() for _ in range(4))
                    s.execute(
                        text(
                            'INSERT INTO paper_order_attempts (id,order_intent_id) VALUES '
                            '(:id,:intent)'
                        ),
                        {"id": attempt, "intent": intent},
                    )
                    s.execute(
                        text("INSERT INTO outbox_actions (id,state) VALUES (:id,'PENDING')"),
                        {"id": outbox},
                    )
                    if case == "entry_dispatch":
                        s.execute(
                            text(
                                'INSERT INTO paper_dispatches '
                                '(id,trade_plan_id,order_intent_id,attempt_id,outbox_action_id) '
                                'VALUES (:id,:plan,:intent,:attempt,:outbox)'
                            ),
                            {
                                "id": uuid4(),
                                "plan": plan_id,
                                "intent": intent,
                                "attempt": attempt,
                                "outbox": outbox,
                            },
                        )
                    else:
                        s.execute(
                            text(
                                'INSERT INTO paper_exit_commands (id,trade_plan_id) VALUES '
                                '(:id,:plan)'
                            ),
                            {"id": command, "plan": plan_id},
                        )
                        s.execute(
                            text(
                                'INSERT INTO paper_exit_actions (id,exit_command_id) VALUES '
                                '(:id,:command)'
                            ),
                            {"id": action, "command": command},
                        )
                        s.execute(
                            text(
                                'INSERT INTO paper_exit_dispatches '
                                '(id,exit_action_id,attempt_id,outbox_action_id) VALUES '
                                '(:id,:action,:attempt,:outbox)'
                            ),
                            {"id": uuid4(), "action": action, "attempt": attempt, "outbox": outbox},
                        )
                before = s.execute(
                    text("SELECT state FROM order_intents WHERE id=:id"), {"id": intent}
                ).scalar_one()
                reasons = _switch_safety_reasons(s, now=observed)
                if case in {"closed", "legacy_positions"}:
                    # The never-written legacy `positions` table is not evidence.
                    assert reasons == ()
                else:
                    assert reasons, case
                if case in {"open_snapshot", "expected_positions"}:
                    assert "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS" in reasons
                assert (
                    s.execute(
                        text("SELECT state FROM order_intents WHERE id=:id"), {"id": intent}
                    ).scalar_one()
                    == before
                )
            outer.rollback()
    finally:
        engine.dispose()
