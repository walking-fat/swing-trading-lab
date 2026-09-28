from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from test_conditional_hold_activation import NOW, REQUEST, setup_governor

from swing_trading_assistant.strategy import mixed_contract_switch as mixed
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.conditional_hold_activation import (
    activate_conditional_hold_research,
)


@pytest.fixture
def proof(monkeypatch):
    cp = dict(
        portfolio_id="p",
        broker_observed_at=NOW,
        portfolio_commitment_snapshot_hash="commit",
        actual_positions={"i": "10"},
        expected_positions={"i": "10"},
        known_open_orders_snapshot_hash="open",
        known_terminal_recent_orders_snapshot_hash="recent",
        known_terminal_recent_orders_observed_after=NOW - timedelta(days=1),
        known_terminal_recent_orders_observed_through=NOW,
        open_order_client_ids=["stop"],
    )
    order = NS(
        symbol="A",
        client_order_id="stop",
        quantity=Decimal(10),
        side=NS(value="sell"),
        order_type="stop",
        time_in_force="gtc",
        status="new",
        filled_quantity=0,
        stop_price=Decimal(90),
    )
    known = NS(complete=True, snapshot_hash="open", identities=(order,))
    plan = NS(
        strategy_version=promotion.RESEARCH_VERSION,
        quantity=10,
        symbol="A",
        exit_lifecycle=NS(exit_policy="fixed-10-v1"),
    )
    exit = NS(
        phase=NS(value="INITIAL_PROTECTION"),
        frozen_entry_quantity=10,
        first_reduction_filled_quantity=0,
        last_broker_position_quantity=10,
        pending_command_id=None,
        pending_runner_stop=None,
        pending_full_exit_kind=None,
        restore_context=None,
        discrepancy_codes=(),
        last_observed_at=NOW - timedelta(days=2),
        previous_confirmed_stop=Decimal(90),
    )
    commitment = NS(
        complete=True,
        snapshot_hash="commit",
        positions={"i": Decimal(10)},
        decision_hashes=("plan",),
    )
    session = MagicMock()
    cp_result = MagicMock()
    cp_result.mappings.return_value.one.return_value = cp
    row_result = MagicMock()
    row_result.mappings.return_value.one.return_value = {"id": "p", "state": "ACTIVE"}
    session.execute.side_effect = lambda q, *args: (
        cp_result if "SELECT c.*" in str(q) else row_result
    )
    monkeypatch.setattr(mixed, "_portfolio_commitment_from_session", lambda *a, **k: commitment)
    monkeypatch.setattr(mixed, "_known_open_orders_from_session", lambda *a, **k: known)
    monkeypatch.setattr(mixed, "_checkpoint_open_order_semantics", lambda *a: known.identities)
    monkeypatch.setattr(
        mixed,
        "_known_terminal_recent_orders_from_session",
        lambda *a, **k: NS(complete=True, snapshot_hash="recent"),
    )
    monkeypatch.setattr(mixed, "_hydrate_verified_plan", lambda *a: plan)
    monkeypatch.setattr(
        mixed,
        "_latest_exit_event",
        lambda *a: {"exit_snapshot": {}, "exit_hash": "x", "discrepancy_codes": []},
    )
    monkeypatch.setattr(mixed, "_hydrate_exit", lambda *a: exit)
    monkeypatch.setattr(mixed, "_verify_exit_event_chain", lambda *a: None)
    return session, cp, order, known, plan, exit, commitment


def test_old_journal_anchor_with_fresh_protection_is_valid(proof):
    assert mixed._protected_contracts(proof[0], now=NOW)[1] == frozenset({"plan"})


@pytest.mark.parametrize(
    "case",
    [
        "stale",
        "future",
        "quantity",
        "stop",
        "partial_stop",
        "unknown_stop",
        "buy",
        "missing_stop",
        "incomplete",
        "commitment",
        "partial_entry",
        "exit_pending",
        "command",
        "old_policy",
        "other_strategy",
    ],
)
def test_fail_closed_protection(proof, case):
    session, cp, order, known, plan, exit, commitment = proof
    if case == "stale":
        cp["broker_observed_at"] = NOW - timedelta(seconds=121)
    if case == "future":
        cp["broker_observed_at"] = NOW + timedelta(seconds=1)
    if case == "quantity":
        order.quantity = Decimal(9)
    if case == "stop":
        order.stop_price = Decimal(89)
    if case == "partial_stop":
        order.filled_quantity = 1
    if case == "unknown_stop":
        order.status = "unknown"
    if case == "buy":
        order.side.value = "buy"
    if case == "missing_stop":
        known.identities = ()
    if case == "incomplete":
        known.complete = False
    if case == "commitment":
        commitment.snapshot_hash = "changed"
    if case == "partial_entry":
        exit.frozen_entry_quantity = 9
    if case == "exit_pending":
        exit.phase.value = "FIRST_REDUCTION_PENDING"
    if case == "command":
        exit.pending_command_id = "queued"
    if case == "old_policy":
        plan.exit_lifecycle.exit_policy = "conditional-hold-v1"
    if case == "other_strategy":
        plan.strategy_version = "other"
    assert mixed._protected_contracts(session, now=NOW) is None


def test_generic_gate_unchanged_and_unsafe_dispatch_still_refuses(monkeypatch):
    reasons = tuple(sorted(mixed._ALLOWED))
    monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda *a, **k: reasons)
    monkeypatch.setattr(mixed, "_protected_contracts", lambda *a, **k: ({}, frozenset({"p"})))
    monkeypatch.setattr(mixed, "unresolved_entries", lambda *a, **k: True)
    assert "MIXED_CONTRACT_UNSAFE_ENTRY_OR_DISPATCH" in mixed.safety_reasons(None, now=NOW)
    monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda *a, **k: ("CIRCUIT",))
    assert mixed.safety_reasons(None, now=NOW) == ("CIRCUIT",)


def test_explicit_mode_preserves_plans_and_has_new_request_hash(monkeypatch):
    factory, session, activation = setup_governor(monkeypatch)
    monkeypatch.setattr(mixed, "safety_reasons", lambda *a, **k: ())
    activate_conditional_hold_research(factory, execute=True, **REQUEST)
    original = [
        c.args[1]["event_data"]
        for c in session.execute.call_args_list
        if "INSERT INTO audit_events" in str(c.args[0])
    ][-1]
    activate_conditional_hold_research(
        factory, execute=True, preserve_existing_contracts=True, **REQUEST
    )
    changed = [
        c.args[1]["event_data"]
        for c in session.execute.call_args_list
        if "INSERT INTO audit_events" in str(c.args[0])
    ][-1]
    assert activation.call_args.kwargs["retire_unsubmitted"] is False
    assert "paper-exit-policy-only-mixed-v1" in changed and original != changed


@pytest.mark.parametrize("state", ["PARTIALLY_FILLED", "UNKNOWN", "SUBMITTING", "FILLED"])
def test_real_unresolved_query_logic_never_exempts_unsafe_entry(state):
    from swing_trading_assistant.strategy.switch_safety import unresolved_entries

    session = MagicMock()
    session.execute.return_value.first.return_value = None
    session.execute.return_value.mappings.return_value.all.return_value = [
        {"decision_hash": "p", "plan_state": "ACTIVE", "state": state}
    ]
    session.execute.return_value.scalar_one.return_value = False
    result = unresolved_entries(
        session,
        checkpoint={"open_order_client_ids": ["stop"]},
        protected_plan_hashes=frozenset({"p"}),
    )
    assert result is (state != "FILLED")
    session.execute.return_value.first.return_value = ("pending-dispatch",)
    assert unresolved_entries(
        session,
        checkpoint={"open_order_client_ids": ["stop"]},
        protected_plan_hashes=frozenset({"p"}),
    )
