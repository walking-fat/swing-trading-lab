"""T6 generic switch gate: open positions allowed only as protected immutable contracts."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy import switch_safety as mixed

NOW = datetime(2026, 9, 27, tzinfo=UTC)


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
        entry_client_order_id="entry",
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
    entry_rows = []
    entry_result = MagicMock()
    entry_result.mappings.return_value.all.return_value = entry_rows
    session.entry_rows = entry_rows
    session.execute.side_effect = lambda q, *args: (
        cp_result if "SELECT c.*" in str(q)
        else entry_result if "paper_order_observations" in str(q)
        else row_result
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
    assert mixed.protected_open_contracts(proof[0], now=NOW)[1] == frozenset({"plan"})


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
        "exit_pending",
        "command",
        "unknown_policy",
        "trailing_v2_not_champion_activatable",
        "not_active",
        "discrepancy",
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
    if case == "exit_pending":
        exit.phase.value = "FIRST_REDUCTION_PENDING"
    if case == "command":
        exit.pending_command_id = "queued"
    if case == "unknown_policy":
        plan.exit_lifecycle.exit_policy = "not-a-policy"
    if case == "trailing_v2_not_champion_activatable":
        # Executable (Shadow) but not CHAMPION_ACTIVATABLE_EXIT_POLICIES (W-04 follow-up).
        plan.exit_lifecycle.exit_policy = "trailing-dead-money-v2"
    if case == "not_active":
        session.execute.side_effect = lambda q, *args: (
            _cp(cp) if "SELECT c.*" in str(q) else _row({"id": "p", "state": "CLOSED"})
        )
    if case == "discrepancy":
        exit.discrepancy_codes = ("EXIT_MISMATCH",)
    assert mixed.protected_open_contracts(session, now=NOW) is None


def _partial(proof, filled=5, planned=11, **row):
    """Shape the proof as a 5-of-11 partial entry protected by one GTC stop for 5."""
    session, cp, order, known, plan, exit, commitment = proof
    plan.quantity = planned
    exit.frozen_entry_quantity = filled
    exit.last_broker_position_quantity = filled
    order.quantity = Decimal(filled)
    cp["actual_positions"] = cp["expected_positions"] = {"i": str(filled)}
    commitment.positions = {"i": Decimal(filled)}
    value = dict(
        intent_state="CANCELED", status="CANCELED", side="BUY",
        observation_quality="CURRENT", requested_quantity=planned,
        cumulative_filled_quantity=filled,
    )
    value.update(row)
    session.entry_rows[:] = [value]
    return session


@pytest.mark.parametrize("state", ["CANCELED", "EXPIRED"])
def test_terminal_partial_entry_is_protected(proof, state):
    session = _partial(proof, intent_state=state, status=state)
    assert mixed.protected_open_contracts(session, now=NOW)[1] == frozenset({"plan"})


def test_full_fill_needs_no_entry_evidence(proof):
    # The full-fill path is unchanged: no entry intent query, no observation needed.
    session = proof[0]
    assert mixed.protected_open_contracts(session, now=NOW)[1] == frozenset({"plan"})
    assert not any(
        "paper_order_observations" in str(c.args[0]) for c in session.execute.call_args_list
    )


@pytest.mark.parametrize(
    "case",
    [
        "working_partially_filled",
        "working_cancel_pending",
        "acknowledged",
        "submitting",
        "unknown",
        "outboxed",
        "quarantined",
        "filled_intent",
        "protected_intent",
        "missing_intent_row",
        "missing_intent_event",
        "missing_observation",
        "observation_still_working",
        "observation_status_mismatch",
        "observation_fill_mismatch",
        "observation_requested_mismatch",
        "observation_stale_quality",
        "observation_sell_side",
        "observation_tie_disagrees",
        "frozen_above_plan",
        "frozen_zero",
        "stops_cover_plan_quantity",
        "evidence_query_error",
    ],
)
def test_partial_entry_fails_closed(proof, case):
    intent_states = {
        "working_partially_filled": "PARTIALLY_FILLED",
        "working_cancel_pending": "CANCEL_PENDING",
        "acknowledged": "ACKNOWLEDGED",
        "submitting": "SUBMITTING",
        "unknown": "UNKNOWN",
        "outboxed": "OUTBOXED",
        "quarantined": "QUARANTINED",
        "filled_intent": "FILLED",
        "protected_intent": "PROTECTED",
        "missing_intent_event": None,
    }
    session = _partial(proof)
    _, cp, order, known, plan, exit, commitment = proof
    row = session.entry_rows[0]
    if case in intent_states:
        row["intent_state"] = intent_states[case]
    if case == "missing_intent_row":
        session.entry_rows.clear()
    if case == "missing_observation":
        row.update(status=None, side=None, observation_quality=None,
                   requested_quantity=None, cumulative_filled_quantity=None)
    if case == "observation_still_working":
        row["status"] = "PARTIALLY_FILLED"
    if case == "observation_status_mismatch":
        row["status"] = "EXPIRED"
    if case == "observation_fill_mismatch":
        row["cumulative_filled_quantity"] = 6
    if case == "observation_requested_mismatch":
        row["requested_quantity"] = 12
    if case == "observation_stale_quality":
        row["observation_quality"] = "STALE"
    if case == "observation_sell_side":
        row["side"] = "SELL"
    if case == "observation_tie_disagrees":
        session.entry_rows.append({**row, "status": "PARTIALLY_FILLED"})
    if case == "frozen_above_plan":
        _partial(proof, filled=12, planned=11)
    if case == "frozen_zero":
        exit.frozen_entry_quantity = 0
    if case == "stops_cover_plan_quantity":
        order.quantity = Decimal(plan.quantity)
    if case == "evidence_query_error":
        row["requested_quantity"] = "not-a-number"
    assert mixed.protected_open_contracts(session, now=NOW) is None


def _cp(value):
    result = MagicMock()
    result.mappings.return_value.one.return_value = value
    return result


def _row(value):
    return _cp(value)


@pytest.mark.parametrize(
    ("strategy", "policy"),
    [
        (promotion.RESEARCH_VERSION, "fixed-10-v1"),
        ("research-conditional-hold-v1", "conditional-hold-v1"),
        ("some-later-promotion", "fixed-10-v1"),
    ],
)
def test_protection_is_generic_over_strategy_and_exit_policy(proof, strategy, policy):
    session, cp, order, known, plan, exit, commitment = proof
    plan.strategy_version = strategy
    plan.exit_lifecycle.exit_policy = policy
    assert mixed.protected_open_contracts(session, now=NOW)[1] == frozenset({"plan"})


class _GateResult:
    def __init__(self, value):
        self.value = value

    def mappings(self):
        return self

    def one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value


class _GateSession:
    """Serves the gate's checkpoint query then the breaker count."""

    def __init__(self, checkpoint, breakers=0):
        self.results = iter((checkpoint, breakers))

    def execute(self, *_a, **_k):
        return _GateResult(next(self.results))


def _open_checkpoint(**changes):
    value = dict(
        status="CLEAR", broker="ALPACA_PAPER", broker_observed_at=NOW, is_complete=True,
        snapshot_has_positions=True, actual_positions={"i": "10"},
        expected_positions={"i": "10"},
    )
    value.update(changes)
    return value


@pytest.fixture
def gate(monkeypatch):
    calls = {}
    monkeypatch.setattr(mixed, "complete_switch_checkpoint", lambda cp: True)

    def unresolved(session, *, checkpoint, protected_plan_hashes=frozenset()):
        calls["protected"] = protected_plan_hashes
        return calls.get("unresolved", False)

    monkeypatch.setattr(mixed, "unresolved_entries", unresolved)
    monkeypatch.setattr(
        mixed, "protected_open_contracts",
        lambda *a, **k: calls.get("protected_result", ({}, frozenset({"p1", "p2"}))),
    )
    return calls


def test_generic_gate_allows_switch_with_open_protected_positions(gate):
    assert promotion._switch_safety_reasons(_GateSession(_open_checkpoint()), now=NOW) == ()
    assert gate["protected"] == frozenset({"p1", "p2"})


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("stale", "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT"),
        ("not_clear", "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT"),
        ("unprotected", "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS"),
        ("evidence_error", "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS"),
        ("partial_or_unknown_entry", "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY"),
        ("breaker", "PAPER_STRATEGY_SWITCH_DEFERRED_CIRCUIT_BREAKER"),
    ],
)
def test_generic_gate_rejects_unsafe_states(gate, monkeypatch, case, reason):
    checkpoint = _open_checkpoint()
    breakers = 0
    if case == "stale":
        checkpoint["broker_observed_at"] = NOW - timedelta(minutes=11)
    if case == "not_clear":
        checkpoint["status"] = "DISCREPANCY"
    if case == "unprotected":
        gate["protected_result"] = None
    if case == "evidence_error":
        def broken(*a, **k):
            raise KeyError("exit_snapshot")

        monkeypatch.setattr(mixed, "protected_open_contracts", broken)
    if case == "partial_or_unknown_entry":
        gate["unresolved"] = True
    if case == "breaker":
        breakers = 1
    reasons = promotion._switch_safety_reasons(_GateSession(checkpoint, breakers), now=NOW)
    assert reason in reasons
    if case in {"stale", "not_clear"}:
        # Protection is never verified against a stale or unclear checkpoint.
        assert "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS" in reasons


def test_flat_book_still_switches_without_protection_proof(gate):
    gate["protected_result"] = None
    flat = _open_checkpoint(
        snapshot_has_positions=False, actual_positions={}, expected_positions={}
    )
    assert promotion._switch_safety_reasons(_GateSession(flat), now=NOW) == ()
    assert gate["protected"] == frozenset()


@pytest.mark.parametrize(
    "state",
    ["PARTIALLY_FILLED", "CANCEL_PENDING", "ACKNOWLEDGED", "UNKNOWN", "SUBMITTING", "FILLED"],
)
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
