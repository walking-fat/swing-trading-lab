"""Reporting evidence survives production numeric storage, but not contradictions."""

import json
import os
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_exit_capability_producer import NOW, _limited

from swing_trading_assistant import capability_reporting_repository as module
from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.exit_capabilities import protection_observation
from swing_trading_assistant.persistence.paper_execution import canonical_hash


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("failure", [
    None, "position_hash", "position_quantity", "original_quantity", "original_missing",
    "original_extra", "original_nan", "original_infinity", "original_invalid",
    "original_not_mapping", "new_snapshot", "changed_order", "incomplete_orders",
    "changed_exit", "changed_exit_state", "pending_command", "pending_dispatch", "emergency",
    "checkpoint",
])
def test_current_cycle_reporting_check_rejects_contradictions(monkeypatch, failure):
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    work, facts = _limited()
    proof = protection_observation(work, facts, limited=True)
    assert proof is not None
    # This repository-level test isolates persisted quantity comparison from the
    # separately tested protection observation builder and journal hydration.
    proof = replace(proof, quantity=26)
    checkpoint, portfolio, snapshot, instrument = (uuid4() for _ in range(4))
    original = {str(instrument): "26"}
    hash_value = canonical_hash({
        "portfolio_id": portfolio, "broker": "ALPACA_PAPER", "broker_observed_at": NOW,
        "positions_are_complete": True, "positions": original,
    })
    expected = SimpleNamespace(
        exit=replace(proof.expected_exit, last_observed_at=NOW)
        if failure == "changed_exit_state" else proof.expected_exit,
        transition=SimpleNamespace(commands=(object(),) if failure == "pending_command" else ()),
        dispatches=(object(),) if failure == "pending_dispatch" else (), plan=work.plan,
    )
    journal = Mock()
    journal.get_exit.return_value = None if failure == "changed_exit" else expected
    monkeypatch.setattr(module, "PostgresPaperExitJournal", lambda _factory: journal)
    emergency = Mock()
    emergency.emergency_exit_required.return_value = failure == "emergency"
    monkeypatch.setattr(module, "PostgresEmergencyExitStateSource", lambda _factory: emergency)
    monkeypatch.setattr(module, "_known_open_orders_from_session", lambda *_a, **_k:
                        SimpleNamespace(complete=failure != "incomplete_orders",
                                        identities=() if failure == "changed_order"
                                        else proof.orders))
    if failure == "original_quantity":
        original[str(instrument)] = "27"
    elif failure == "original_missing":
        original = {}
    elif failure == "original_extra":
        original[str(uuid4())] = "1"
    elif failure in {"original_nan", "original_infinity", "original_invalid"}:
        original[str(instrument)] = {
            "original_nan": "NaN", "original_infinity": "Infinity", "original_invalid": "invalid",
        }[failure]
    elif failure == "original_not_mapping":
        original = []
    try:
        with engine.connect() as connection:
            # Copy the actual migrated column types, including numeric(20,8)
            # and JSONB. Unconstrained synthetic NUMERIC tables mask the defect.
            columns = {
                "portfolios": "id, portfolio_key",
                "instruments": "id, symbol",
                "paper_broker_checkpoints":
                "id, portfolio_id, position_snapshot_id, checkpoint_hash, status, broker, "
                "broker_observed_at, recorded_at, actual_positions",
                "paper_position_snapshots": "id, portfolio_id, is_complete, content_hash, "
                "broker_observed_at, ingested_at",
                "paper_position_snapshot_items": "snapshot_id, instrument_id, quantity",
            }
            for table, selected in columns.items():
                connection.execute(text(
                    f"CREATE TEMP TABLE {table} AS SELECT {selected} "
                    f"FROM public.{table} WITH NO DATA"
                ))
            quantity_type = connection.execute(text(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid='pg_temp.paper_position_snapshot_items'::regclass "
                "AND attname='quantity'"
            )).scalar_one()
            assert quantity_type == "numeric(20,8)"
            connection.execute(text("INSERT INTO portfolios VALUES (:id,'CHAMPION_PAPER')"),
                               {"id": portfolio})
            connection.execute(text("INSERT INTO instruments VALUES (:id,:symbol)"),
                               {"id": instrument, "symbol": work.plan.symbol})
            connection.execute(text("INSERT INTO paper_broker_checkpoints VALUES "
                                    "(:id,:portfolio,:snapshot,:hash,'CLEAR','ALPACA_PAPER',:at,:at,"
                                    "CAST(:actual AS jsonb))"),
                               {"id": checkpoint, "portfolio": portfolio, "snapshot": snapshot,
                                "hash": "b" * 64 if failure == "checkpoint" else "a" * 64,
                                "at": NOW, "actual": json.dumps(original)})
            connection.execute(text("INSERT INTO paper_position_snapshots VALUES "
                                    "(:id,:portfolio,true,:hash,:at,:at)"),
                               {"id": snapshot, "portfolio": portfolio, "at": NOW,
                                "hash": "0" * 64 if failure == "position_hash" else hash_value})
            connection.execute(text("INSERT INTO paper_position_snapshot_items VALUES "
                                    "(:snapshot,:instrument,:quantity)"),
                               {"snapshot": snapshot, "instrument": instrument,
                                "quantity": Decimal(
                                    "27" if failure == "position_quantity" else "26")})
            stored_quantity = connection.execute(text(
                "SELECT quantity FROM paper_position_snapshot_items"
            )).scalar_one()
            assert str(stored_quantity) == (
                "27.00000000" if failure == "position_quantity" else "26.00000000"
            )
            if failure is None:
                stored_original = connection.execute(text(
                    "SELECT actual_positions FROM paper_broker_checkpoints"
                )).scalar_one()
                assert stored_original == {str(instrument): "26"}
                # Assert the regression is exercised, not only mathematical equality.
                assert canonical_hash({str(instrument): stored_quantity}) != canonical_hash(
                    stored_original
                )
            if failure == "new_snapshot":
                connection.execute(text("INSERT INTO paper_position_snapshots VALUES "
                                        "(:id,:portfolio,true,:hash,:at,:at)"),
                                   {"id": uuid4(), "portfolio": portfolio, "hash": hash_value,
                                    "at": NOW + timedelta(seconds=1)})
            connection.commit()
            verifier = module.PostgresProtectionReportingVerifier(sessionmaker(bind=connection))
            lines = []
            with diagnostics.cycle(lines.append):
                assert verifier.verify((proof,), checkpoint_id=checkpoint, checkpoint_hash="a" * 64,
                                       now=NOW + timedelta(seconds=8)) is (failure is None)
            expected_reason = {
                "position_hash": "VERIFY_POSITION_HASH_INVALID",
                "position_quantity": "VERIFY_POSITION_VALUE_INVALID",
                "original_quantity": "VERIFY_POSITION_VALUE_INVALID",
                "original_missing": "VERIFY_POSITION_SHAPE_INVALID",
                "original_extra": "VERIFY_POSITION_SHAPE_INVALID",
                "original_nan": "VERIFY_POSITION_VALUE_INVALID",
                "original_infinity": "VERIFY_POSITION_VALUE_INVALID",
                "original_invalid": "VERIFY_POSITION_VALUE_INVALID",
                "original_not_mapping": "VERIFY_POSITION_SHAPE_INVALID",
                "new_snapshot": "VERIFY_SNAPSHOT_SUPERSEDED",
                "changed_order": "VERIFY_ORDERS_MISMATCH",
                "incomplete_orders": "VERIFY_ORDERS_MISMATCH",
                "changed_exit": "VERIFY_LIFECYCLE_CHANGED",
                "changed_exit_state": "VERIFY_LIFECYCLE_CHANGED",
                "pending_command": "VERIFY_LIFECYCLE_CHANGED",
                "pending_dispatch": "VERIFY_LIFECYCLE_CHANGED",
                "emergency": "VERIFY_EMERGENCY_UNCLEAR",
                "checkpoint": "VERIFY_CHECKPOINT_INVALID",
            }.get(failure)
            emitted = [json.loads(line)["reason"] for line in lines
                       if json.loads(line).get("stage") == "capability_reporting"]
            assert emitted == ([expected_reason] if expected_reason else [])
    finally:
        engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("context_failure", [
    None, "stale", "future", "account_incomplete", "account_blocked", "trading_blocked",
    "suspended", "account_time", "account_status", "currency", "cash_zero",
    "equity_zero", "open_incomplete", "checkpoint_mismatch",
    "discrepancy", "control_open", "control_hash", "control_future",
])
def test_checkpoint_writer_numeric_round_trip_remains_verified(monkeypatch, context_failure):
    """Use the production writer and migrated SQL types, not a hand-built JSON hash."""
    from swing_trading_assistant.persistence import paper_execution as persistence

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    work, facts = _limited()
    proof = protection_observation(work, facts, limited=True)
    assert proof is not None
    proof = replace(proof, quantity=26)
    instrument = uuid4()
    positions = {instrument: Decimal("26")}
    known = SimpleNamespace(complete=True, snapshot_hash="a" * 64,
                            identities=(), client_order_ids=())
    commitment = SimpleNamespace(complete=True, snapshot_hash="b" * 64, positions=positions)
    # Lifecycle and order evidence are independent of this serialization regression.
    # Stub both pre-read and atomic re-read consistently; persistence stays real.
    for name in ("_known_open_orders_from_session", "_known_terminal_recent_orders_from_session"):
        monkeypatch.setattr(persistence, name, lambda *_a, **_k: known)
    monkeypatch.setattr(persistence, "_portfolio_commitment_from_session",
                        lambda *_a, **_k: commitment)
    journal = Mock()
    journal.get_exit.return_value = SimpleNamespace(
        exit=proof.expected_exit, transition=SimpleNamespace(commands=()),
        dispatches=(), plan=work.plan,
    )
    monkeypatch.setattr(module, "PostgresPaperExitJournal", lambda _factory: journal)
    emergency = Mock()
    emergency.emergency_exit_required.return_value = False
    monkeypatch.setattr(module, "PostgresEmergencyExitStateSource", lambda _factory: emergency)
    monkeypatch.setattr(module, "_known_open_orders_from_session", lambda *_a, **_k:
                        SimpleNamespace(complete=True, identities=proof.orders))
    try:
        with engine.connect() as connection:
            # Full migrated tables retain defaults, checks, indexes and numeric
            # precision. Connection-local copies avoid contaminating later tests.
            for table in (
                "portfolios", "instruments", "paper_account_observations",
                "paper_position_snapshots", "paper_position_snapshot_items",
                "paper_position_reconciliations", "paper_broker_checkpoints", "audit_events",
                "circuit_breaker_events",
            ):
                connection.execute(text(
                    f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL)"
                ))
            connection.commit()
            factory = sessionmaker(bind=connection)
            repository = persistence.PostgresPaperExecutionRepository(factory)
            monkeypatch.setattr(repository, "list_known_open_orders", lambda **_k: known)
            monkeypatch.setattr(repository, "list_known_terminal_recent_orders", lambda **_k: known)
            monkeypatch.setattr(repository, "portfolio_commitment", lambda **_k: commitment)
            portfolio = repository.ensure_champion_portfolio(created_at=NOW)
            connection.execute(text(
                "INSERT INTO instruments(id,symbol,asset_type,exchange,created_at) "
                "VALUES(:id,:symbol,'STOCK','NASDAQ',:at)"
            ), {"id": instrument, "symbol": proof.report.symbol, "at": NOW})
            connection.commit()
            recent_hash = canonical_hash({
                "broker": "ALPACA_PAPER",
                "broker_observed_at": NOW, "orders": (),
            })
            draft = persistence.PreEntryBrokerCheckpointDraft(
                portfolio_id=portfolio, broker="ALPACA_PAPER", account_status="ACTIVE",
                currency="USD", cash=Decimal(10000), equity=Decimal(12600),
                non_marginable_buying_power=Decimal(10000), trading_blocked=False,
                account_blocked=False, trade_suspended_by_user=False, account_is_complete=True,
                positions_are_complete=True, open_orders_are_complete=True,
                recent_orders_are_complete=True,
                positions=(persistence.PositionLine(instrument, Decimal("26"),
                                                    Decimal(100), Decimal(26)),),
                expected_positions=positions, open_order_client_ids=(), recent_order_client_ids=(),
                required_notional=Decimal(0), broker_observed_at=NOW, recorded_at=NOW,
                idempotency_key=uuid4().hex, known_terminal_recent_orders_are_complete=True,
                known_terminal_recent_orders_snapshot_hash=known.snapshot_hash,
                known_terminal_recent_orders_observed_after=NOW - timedelta(days=1),
                known_terminal_recent_orders_observed_through=NOW,
                recent_order_semantic_snapshot_hash=recent_hash,
                known_open_orders_are_complete=True,
                known_open_orders_snapshot_hash=known.snapshot_hash,
                portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
            )
            recorded = repository.record_pre_entry_checkpoint(draft)
            assert recorded.discrepancy_codes == (), recorded.discrepancy_codes
            assert recorded.created and recorded.status == "CLEAR"
            row = connection.execute(text(
                "SELECT checkpoint.actual_positions, item.quantity "
                "FROM paper_broker_checkpoints checkpoint "
                "JOIN paper_position_snapshot_items item "
                "ON item.snapshot_id=checkpoint.position_snapshot_id "
                "WHERE checkpoint.id=:id"
            ), {"id": recorded.checkpoint_id}).mappings().one()
            assert row["actual_positions"] == {str(instrument): "26"}
            assert str(row["quantity"]) == "26.00000000"
            connection.commit()
            assert module.PostgresProtectionReportingVerifier(factory).verify(
                (proof,), checkpoint_id=recorded.checkpoint_id,
                checkpoint_hash=recorded.checkpoint_hash, now=NOW + timedelta(seconds=8),
            )
            mutations = {
                "account_incomplete": "UPDATE paper_account_observations SET is_complete=false",
                "account_blocked": "UPDATE paper_account_observations SET account_blocked=true",
                "trading_blocked": "UPDATE paper_account_observations SET trading_blocked=true",
                "suspended": "UPDATE paper_account_observations SET trade_suspended_by_user=true",
                "account_time": "UPDATE paper_account_observations SET "
                "broker_observed_at=broker_observed_at + interval '1 second'",
                "account_status": "UPDATE paper_broker_checkpoints SET account_status='INACTIVE'",
                "currency": "UPDATE paper_broker_checkpoints SET currency='CAD'",
                "cash_zero": "UPDATE paper_account_observations SET cash=0, "
                "non_marginable_buying_power=0",
                "equity_zero": "UPDATE paper_account_observations SET equity=0",
                "open_incomplete": "UPDATE paper_broker_checkpoints SET open_orders_complete=false",
                "checkpoint_mismatch": "UPDATE paper_broker_checkpoints SET status='MISMATCH'",
                "discrepancy": "UPDATE paper_broker_checkpoints "
                "SET discrepancy_codes='[\"UNKNOWN\"]'::jsonb",
            }
            if context_failure in mutations:
                connection.execute(text(mutations[context_failure]))
            if context_failure in {"control_open", "control_hash", "control_future"}:
                control = dict(scope_type="PORTFOLIO", scope_key="CHAMPION_PAPER",
                               breaker_type="TEST_CONTROL", state="OPEN", reason_code="TEST",
                               evidence={})
                connection.execute(text("""
                    INSERT INTO circuit_breaker_events
                      (id,scope_type,scope_key,breaker_type,event_version,state,reason_code,
                       event_hash,evidence,occurred_at,idempotency_key)
                    VALUES (:id,'PORTFOLIO','CHAMPION_PAPER','TEST_CONTROL',1,'OPEN','TEST',
                            :hash,'{}'::jsonb,:at,:key)
                """), {"id": uuid4(), "hash": "0"*64 if context_failure == "control_hash"
                        else canonical_hash(control), "key": uuid4().hex, "at": NOW + timedelta(
                            seconds=20 if context_failure == "control_future" else 0)})
            connection.commit()
            checked_at = NOW + timedelta(
                seconds={"stale": 121, "future": -1}.get(context_failure, 8),
            )
            context = module.PostgresProtectionReportingVerifier(factory).reporting_context(
                now=checked_at,
            )
            if context_failure in {None, "cash_zero"}:
                assert context is not None
                assert context.checkpoint_id == recorded.checkpoint_id
                assert context.checkpoint_hash == recorded.checkpoint_hash
                assert context.broker_observed_at == NOW
            else:
                assert context is None
    finally:
        engine.dispose()
