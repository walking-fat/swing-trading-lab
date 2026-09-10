import json
import os
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from test_paper_exit_persistence import _plan
from test_ui_contracts import NOW, _opportunity, _snapshot

from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.ui_api.contracts import build_opportunities_view
from swing_trading_assistant.ui_api.paper_context import (
    PLAN_CONTEXT_SQL,
    plan_context,
    with_paper_plans,
)


def fixture():
    plan = _plan()
    snapshot = plan_snapshot(plan)
    snapshot["decision_hash"] = canonical_hash({k: v for k, v in snapshot.items() if k not in {
        "decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional",
    }})
    row = {"id": UUID(int=2), "decision_hash": snapshot["decision_hash"],
           "decision_snapshot": snapshot, "quantity": plan.quantity,
           "entry_trigger": plan.entry_trigger, "maximum_entry": plan.maximum_entry,
           "initial_stop": plan.initial_stop, "valid_from": plan.valid_from,
           "expires_at": plan.expires_at, "state": "PUBLISHED_NO_SUBMISSION",
           "signal_hash": "a" * 64, "signal_session": NOW.date(), "symbol": plan.symbol,
           "entry_state": None, "entry_updated_at": NOW, "client_order_id": "entry-1"}
    request = {"trade_plan_id": str(row["id"]), "plan_decision_hash": row["decision_hash"],
               "client_order_id": "entry-1"}
    row["request_snapshot"] = request
    row["request_hash"] = canonical_hash({"trade_plan_id": row["id"], "purpose": "ENTRY",
                                          "client_order_id": "entry-1",
                                          "request_snapshot": request})
    opportunity = _opportunity().model_copy(update={
        "symbol": plan.symbol, "strategy_version": plan.strategy_version,
        "signal_session": NOW.date(),
    })
    return build_opportunities_view(_snapshot((opportunity,)), now=NOW).items[0], row


@pytest.mark.parametrize("state,entry,expected", [
    ("PUBLISHED_NO_SUBMISSION", None, "PLAN_PENDING"),
    ("CANCELED", None, "PLAN_CANCELED"), ("EXPIRED", None, "PLAN_EXPIRED"),
    ("ACTIVE", "SUBMITTING", "ENTRY_PENDING"),
    ("ACTIVE", "ACKNOWLEDGED", "ENTRY_SUBMITTED"),
    ("ACTIVE", "PARTIALLY_FILLED", "FILL_RECORDED"),
    ("ACTIVE", "PROTECTED", "FILL_RECORDED"),
    ("ACTIVE", "QUARANTINED", "UNKNOWN"),
])
def test_plan_record_is_independent_of_research_window_and_current_holdings(state, entry, expected):
    item, row = fixture()
    row.update(state=state, entry_state=entry)
    result = plan_context(item, [row], now=NOW)
    assert result is not None and result.status == expected
    assert item.entry_status == "WINDOW_OPEN_PRICE_UNCHECKED"
    assert "position" not in result.model_dump()


def test_same_symbol_different_signal_or_strategy_and_ambiguous_revisions_stay_unknown():
    item, row = fixture()
    assert plan_context(item, [{**row, "signal_hash": "d" * 64}], now=NOW) is None
    assert plan_context(item.model_copy(update={"strategy_version": "different"}),
                        [row], now=NOW) is None
    assert plan_context(item, [row, row], now=NOW) is None
    assert plan_context(item, [], now=NOW) is None


def test_corrupt_plan_or_intent_and_future_records_do_not_supply_context():
    item, row = fixture()
    assert plan_context(item, [{**row, "decision_hash": "e" * 64}], now=NOW) is None
    row["entry_state"] = "FILLED"
    assert plan_context(item, [{**row, "request_hash": "e" * 64}], now=NOW) is None
    assert plan_context(item, [{**row, "entry_updated_at": NOW + timedelta(seconds=1)}],
                        now=NOW) is None


def test_plan_query_failure_preserves_research():
    def unavailable():
        raise SQLAlchemyError("database unavailable")
    view = build_opportunities_view(_snapshot((_opportunity(),)), now=NOW)
    assert with_paper_plans(unavailable, view, now=NOW) == view


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                    reason="requires local PostgreSQL")
def test_sql_reads_latest_intent_event_instead_of_initial_state():
    item, row = fixture()
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin():
            # Temporary copies exercise the production query without changing persisted data.
            for table in ("instruments", "signals", "trade_plans", "order_intents",
                          "order_intent_events"):
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP "
                                        f"AS SELECT * FROM public.{table} WITH NO DATA"))
            connection.execute(text("INSERT INTO instruments (id, symbol) VALUES (:id, :symbol)"),
                               {"id": UUID(int=1), "symbol": item.symbol})
            connection.execute(text("INSERT INTO signals (id, instrument_id, decision_hash, "
                                    "signal_session) VALUES (:id, :id, :hash, :date)"),
                               {"id": UUID(int=1), "hash": item.source_decision_hash,
                                "date": item.signal_session})
            connection.execute(text("""
                INSERT INTO trade_plans (id, signal_id, portfolio, published_at, decision_hash,
                  quantity, entry_trigger, maximum_entry, initial_stop, valid_from, expires_at,
                  decision_snapshot, state)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', :now, :decision_hash, :quantity,
                  :entry_trigger, :maximum_entry, :initial_stop, :valid_from, :expires_at,
                  CAST(:snapshot AS jsonb), 'ACTIVE')
            """), {**row, "signal_id": UUID(int=1), "now": NOW,
                    "snapshot": json.dumps(row["decision_snapshot"], default=str)})
            connection.execute(text("""
                INSERT INTO order_intents (id, trade_plan_id, purpose, state, updated_at,
                                           client_order_id, request_snapshot, request_hash)
                VALUES (:intent_id, :id, 'ENTRY', 'PROPOSED', :now, :client_order_id,
                        CAST(:request AS jsonb), :request_hash)
            """), {**row, "intent_id": UUID(int=3), "now": NOW,
                    "request": json.dumps(row["request_snapshot"])})
            for version, state in enumerate(("ACKNOWLEDGED", "FILLED", "PROTECTED"), 1):
                connection.execute(text("""
                    INSERT INTO order_intent_events
                      (order_intent_id, event_version, state, occurred_at)
                    VALUES (:id, :version, :state, :now)
                """), {"id": UUID(int=3), "version": version, "state": state, "now": NOW})
                rows = connection.execute(text(PLAN_CONTEXT_SQL), {
                    "hashes": [item.source_decision_hash], "now": NOW,
                }).mappings().all()
                result = plan_context(item, rows, now=NOW)
                assert rows[0]["entry_state"] == state
                assert result is not None
                assert result.status == ("ENTRY_SUBMITTED" if version == 1 else "FILL_RECORDED")
    finally:
        engine.dispose()
