"""Real planner lineage and immutable PG exit rows must survive reader upgrades.

Invoked by the real research-planner/claim integration fixture, after the entry
fill has been journaled. Neither commitment SQL nor its policy verifier is mocked.
Each variation appends a latest event inside a rolled-back savepoint.
"""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text

from swing_trading_assistant.persistence.paper_execution import (
    _portfolio_commitment_from_session,
    canonical_hash,
    canonical_json,
)


def assert_versioned_commitment(factory, connection, plan, portfolio_id, now):
    latest = connection.execute(text(
        "SELECT * FROM paper_exit_events WHERE plan_decision_hash=:hash "
        "ORDER BY event_version DESC LIMIT 1"
    ), {"hash": plan.decision_hash}).mappings().one()
    instrument_id = connection.execute(text(
        "SELECT instrument.id FROM instruments instrument JOIN signals signal "
        "ON signal.instrument_id=instrument.id JOIN trade_plans plan ON plan.signal_id=signal.id "
        "WHERE plan.decision_hash=:hash"
    ), {"hash": plan.decision_hash}).scalar_one()
    expected_positions = {instrument_id: Decimal(plan.quantity)}
    legacy = deepcopy(latest["exit_snapshot"])
    assert "observation_evidence_version" not in legacy
    assert legacy["last_broker_position_quantity"] == plan.quantity
    with factory() as session:
        original = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
    assert original.complete, original.discrepancy_codes
    assert original.positions == expected_positions

    valid_cases = {"legacy", "v1", "v1_restored", "v1_restore_pending"}
    cases = (
        "legacy", "v1", "v1_restored", "v1_restore_pending", "unknown_version",
        "boolean_version", "missing_version_clock", "extra_field", "missing_field",
        "corrupt_hash", "wrong_plan", "wrong_symbol", "wrong_phase", "wrong_entry_identity",
        "negative_quantity", "fractional_quantity", "missing_quantity", "missing_observed_at",
        "naive_observed_at", "malformed_restore",
    )
    for case in cases:
        raw = deepcopy(legacy)
        raw["last_observed_at"] = (now + timedelta(seconds=10)).isoformat()
        if case != "legacy":
            raw.update(observation_evidence_version=1, last_full_trade_observed_at=None)
        if case == "v1_restored":
            raw.update(restore_context=None, restored_actions=[[
                "FIRST_REDUCTION", "root-command", "restored-stop", "failed-command",
            ]])
        elif case == "v1_restore_pending":
            raw.update(
                phase="PROTECTION_RESTORE_PENDING", pending_command_id="restore-command",
                restored_actions=[], restore_context={
                    "original_command_id": "failed-command", "stop_price": str(plan.initial_stop),
                    "quantity": plan.quantity, "client_order_id": "old-stop",
                    "broker_order_id": "old-broker-stop", "original_kind": "FIRST_REDUCTION",
                    "root_command_id": "root-command", "additional_stops": [],
                },
            )
        elif case == "unknown_version":
            raw["observation_evidence_version"] = 2
        elif case == "boolean_version":
            raw["observation_evidence_version"] = True
        elif case == "missing_version_clock":
            del raw["last_full_trade_observed_at"]
        elif case == "extra_field":
            raw["unrecognized_authority"] = True
        elif case == "missing_field":
            del raw["pending_runner_stop"]
        elif case == "wrong_plan":
            raw["plan_decision_hash"] = "0" * 64
        elif case == "wrong_symbol":
            raw["symbol"] = "OTHER"
        elif case == "wrong_entry_identity":
            raw["entry_client_order_id"] = "unrelated-order"
        elif case == "negative_quantity":
            raw["last_broker_position_quantity"] = -1
        elif case == "fractional_quantity":
            raw["last_broker_position_quantity"] = "1.5"
        elif case == "missing_quantity":
            raw["last_broker_position_quantity"] = None
        elif case == "missing_observed_at":
            raw["last_observed_at"] = None
        elif case == "naive_observed_at":
            raw["last_observed_at"] = now.replace(tzinfo=None).isoformat()
        elif case == "malformed_restore":
            raw.update(restore_context={"quantity": plan.quantity}, restored_actions=[])
        digest = "0" * 64 if case == "corrupt_hash" else canonical_hash(raw)
        phase = "RUNNER" if case == "wrong_phase" else raw["phase"]
        with connection.begin_nested() as rollback:
            connection.execute(text(
                "INSERT INTO paper_exit_events (id,trade_plan_id,plan_decision_hash,event_version,"
                "phase,previous_exit_hash,exit_hash,transition_hash,exit_snapshot,command_hashes,"
                "action_hashes,discrepancy_codes,idempotency_key,occurred_at) VALUES "
                "(:id,:plan,:decision,:version,:phase,:previous,:hash,:transition,"
                "CAST(:raw AS jsonb),"
                "'[]','[]','[]',:key,:now)"
            ), {
                "id": uuid4(), "plan": latest["trade_plan_id"], "decision": plan.decision_hash,
                "version": latest["event_version"] + 1, "phase": phase,
                "previous": latest["exit_hash"], "hash": digest,
                "transition": canonical_hash({"case": case, "exit_hash": digest}),
                "raw": canonical_json(raw), "key": str(uuid4()), "now": now,
            })
            with factory() as session:
                actual = _portfolio_commitment_from_session(session, portfolio_id=portfolio_id)
            if case in valid_cases:
                assert actual.complete, (case, actual.discrepancy_codes)
                assert actual.positions == expected_positions, case
                assert actual.active_plan_count == original.active_plan_count, case
                assert actual.snapshot_hash != original.snapshot_hash, case
            else:
                assert not actual.complete, case
                assert "PORTFOLIO_ACTIVE_PLAN_EVIDENCE_INVALID" in actual.discrepancy_codes, case
                assert actual.positions == {}, case
            rollback.rollback()
    with factory() as session:
        assert _portfolio_commitment_from_session(
            session, portfolio_id=portfolio_id
        ) == original
