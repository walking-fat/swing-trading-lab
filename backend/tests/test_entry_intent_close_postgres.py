"""A naturally closed plan terminates its ENTRY intent (runtime + 0037 backfill)."""

import importlib.util
import os
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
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
    validate_intent_transition,
)
from swing_trading_assistant.persistence.paper_exit import (
    _close_filled_entry_intents,
    _exit_snapshot,
    _insert_exit_event,
)
from swing_trading_assistant.strategy.promotion import _switch_safety_reasons

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/0037_entry_intent_closed.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("m0037", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_filled_entry_may_close_but_not_skip_fill():
    validate_intent_transition("FILLED", "CLOSED")
    validate_intent_transition("PROTECTED", "CLOSED")
    with pytest.raises(ValueError):
        validate_intent_transition("ACKNOWLEDGED", "CLOSED")


def _seed_closed(s, *, flat: bool = True):
    plan = _plan()
    inputs = {
        k: v
        for k, v in asdict(plan).items()
        if k not in {"decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional"}
    }
    plan = replace(plan, decision_hash=canonical_hash(inputs))
    plan_id = _seed_unsubmitted_plan(s, _seed_baseline(s))
    s.execute(text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'"))
    s.execute(
        text(
            "UPDATE trade_plans SET state='CLOSED',decision_snapshot=CAST(:snap AS jsonb),"
            "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,"
            "initial_stop=:stop,quantity=:quantity,valid_from=:start,expires_at=:end,"
            "published_at=:start WHERE id=:id"
        ),
        {
            "id": plan_id,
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
    intent = uuid4()
    s.execute(
        text(
            "INSERT INTO order_intents (id,trade_plan_id,purpose,state,idempotency_key,"
            "request_snapshot,created_at,updated_at,request_hash,client_order_id) "
            "VALUES (:id,:plan,'ENTRY','FILLED',:key,'{}',:now,:now,:hash,:client)"
        ),
        {
            "id": intent,
            "plan": plan_id,
            "key": str(intent),
            "now": NOW,
            "hash": canonical_hash({}),
            "client": initial.entry_client_order_id,
        },
    )
    s.execute(
        text(
            "INSERT INTO order_intent_events (id,order_intent_id,event_version,state,"
            "reason_code,event_hash,event_data,idempotency_key,occurred_at) "
            "VALUES (:id,:intent,1,'FILLED','TEST',:hash,'{}',:key,:now)"
        ),
        {
            "id": uuid4(),
            "intent": intent,
            "hash": canonical_hash({"intent_id": intent, "state": "FILLED", "reason_code": "TEST"}),
            "key": f"test-filled:{intent}",
            "now": NOW,
        },
    )
    _insert_exit_event(
        s, plan_id=plan_id, exit=initial, previous_exit_hash=None, commands=(), actions=(),
        discrepancy_codes=(), version=1, occurred_at=NOW,
    )
    closed = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.CLOSED,
        last_broker_position_quantity=0 if flat else 5,
        last_observed_at=NOW,
    )
    _insert_exit_event(
        s, plan_id=plan_id, exit=closed,
        previous_exit_hash=canonical_hash(_exit_snapshot(initial)), commands=(), actions=(),
        discrepancy_codes=(), version=2, occurred_at=NOW,
    )
    return plan_id, intent, closed


def _latest(s, intent):
    return s.execute(
        text(
            "SELECT state, reason_code, event_version FROM order_intent_events "
            "WHERE order_intent_id=:id ORDER BY event_version DESC LIMIT 1"
        ),
        {"id": intent},
    ).one()


@pytest.mark.parametrize("path", ["backfill", "runtime", "not_flat"])
def test_closed_plan_entry_intent_becomes_closed(path):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
            with factory.begin() as s:
                plan_id, intent, closed = _seed_closed(s, flat=path != "not_flat")
                history_before = s.execute(
                    text("SELECT count(*) FROM order_intent_events WHERE order_intent_id=:id"),
                    {"id": intent},
                ).scalar_one()
                if path == "runtime":
                    _close_filled_entry_intents(
                        s, plan_id=plan_id, entry_client_order_id=closed.entry_client_order_id,
                        exit_hash=canonical_hash(_exit_snapshot(closed)), occurred_at=NOW,
                    )
                    # Backfill after runtime close is a no-op (same idempotency key).
                    assert _migration().backfill(s.connection()) == 0
                else:
                    count = _migration().backfill(s.connection())
                    assert count == (0 if path == "not_flat" else 1)
                    assert _migration().backfill(s.connection()) == 0
                latest = _latest(s, intent)
                if path == "not_flat":
                    assert latest.state == "FILLED"
                else:
                    _assert_closed(s, intent, latest, history_before)
            outer.rollback()
    finally:
        engine.dispose()


def _assert_closed(s, intent, latest, history_before):
    assert (latest.state, latest.reason_code, latest.event_version) == (
        "CLOSED", "PLAN_EXIT_CLOSED_FLAT", 2,
    )
    # Append-only: the FILLED fact is still there.
    assert s.execute(
        text("SELECT count(*) FROM order_intent_events WHERE order_intent_id=:id"),
        {"id": intent},
    ).scalar_one() == history_before + 1
    row = s.execute(
        text(
            "SELECT event_hash, event_data FROM order_intent_events "
            "WHERE order_intent_id=:id AND state='CLOSED'"
        ),
        {"id": intent},
    ).one()
    assert row.event_hash == canonical_hash(
        {"intent_id": intent, "state": "CLOSED", "data": row.event_data}
    )
    observed = NOW + timedelta(seconds=1)
    _seed_checkpoint(s, observed)
    assert _switch_safety_reasons(s, now=observed) == ()
