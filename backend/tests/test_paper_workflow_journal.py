from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    PaperOrderSide,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    CommandKind,
    ExecutionCommand,
    PaperExecution,
    PaperExecutionState,
)
from swing_trading_assistant.persistence.paper_execution import (
    entry_intent_idempotency_key,
    stable_id,
)
from swing_trading_assistant.persistence.paper_workflow import (
    LATEST_POSITION_QUANTITY_SQL,
    PostgresPaperExecutionJournal,
    _append_broker_order,
    _dispatch_recovery_flags,
    _ensure_intent,
    _ensure_submission_states,
    _release_unfilled_terminal_plan,
)

NOW = datetime(2026, 9, 2, 16, 0, tzinfo=UTC)


class _Result:
    def __init__(
        self, *, scalar: object | None = None, mapping: dict[str, object] | None = None
    ) -> None:
        self._scalar = scalar
        self._mapping = mapping

    def scalar_one_or_none(self) -> object | None:
        return self._scalar

    def scalar_one(self) -> object:
        assert self._scalar is not None
        return self._scalar

    def mappings(self) -> _Result:
        return self

    def one(self) -> dict[str, object]:
        assert self._mapping is not None
        return self._mapping


class _FakeSession:
    def __init__(self, results: list[_Result] | None = None) -> None:
        self.results = list(results or ())
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, statement: object, parameters: dict[str, object] | None = None) -> _Result:
        self.calls.append((str(statement), parameters or {}))
        return self.results.pop(0) if self.results else _Result()


class _Factory:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def begin(self) -> _Factory:
        return self

    def __enter__(self) -> _FakeSession:
        return self.session

    def __exit__(self, *args: object) -> None:
        return None


def test_postgres_adapter_exposes_the_complete_workflow_journal_contract() -> None:
    expected = {
        "prepare_entry_submission",
        "journal_transition",
        "record_dispatch_outcome",
        "mark_dispatch_sent",
        "reconciliation_report",
        "record_review",
    }
    assert expected.issubset(set(dir(PostgresPaperExecutionJournal)))


def test_sent_boundary_is_durable_before_http_and_replay_forces_lookup() -> None:
    dispatch_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    dispatch = {
        "id": dispatch_id,
        "trade_plan_id": uuid.uuid4(),
        "order_intent_id": uuid.uuid4(),
        "attempt_id": attempt_id,
        "outbox_action_id": uuid.uuid4(),
        "command_kind": "SUBMIT_ENTRY",
        "idempotency_key": "paper-entry:" + "a" * 64,
        "command_hash": "b" * 64,
        "command_snapshot": {},
    }
    session = _FakeSession(
        [
            _Result(mapping=dispatch),
            _Result(),  # W-47: portfolio lock (entry only)
            _Result(),  # attempt lock
            _Result(),  # no attempt event yet
            _Result(scalar=False),  # W-47: the latest authority is not killed
            _Result(),
            _Result(),
            _Result(scalar=0),
        ]
    )
    journal = PostgresPaperExecutionJournal(_Factory(session))  # type: ignore[arg-type]

    assert journal.mark_dispatch_sent(dispatch_id=str(dispatch_id), sent_at=NOW)
    event_insert = next(
        call for call in session.calls if "INSERT INTO paper_order_attempt_events" in call[0]
    )
    assert event_insert[1]["event_type"] == "SENT"
    assert event_insert[1]["event_data"] == '{"boundary":"BEFORE_BROKER_HTTP"}'
    # W-47 A4a: portfolio lock, then attempt lock (the abandonment's order).
    scopes = [params.get("scope") for _, params in session.calls if "scope" in params]
    assert scopes[:2] == ["portfolio-entry-claim:CHAMPION_PAPER", f"attempt:{attempt_id}"]

    replay_session = _FakeSession([
        _Result(mapping=dispatch), _Result(), _Result(), _Result(scalar="SENT"),
    ])
    replay = PostgresPaperExecutionJournal(  # type: ignore[arg-type]
        _Factory(replay_session)
    )
    assert not replay.mark_dispatch_sent(dispatch_id=str(dispatch_id), sent_at=NOW)
    assert not any(
        "INSERT INTO paper_order_attempt_events" in statement
        for statement, _ in replay_session.calls
    )


def test_dispatch_recovery_flags_distinguish_lookup_only_from_terminal() -> None:
    assert _dispatch_recovery_flags(None) == (True, False)
    for event in ("SENT", "UNKNOWN", "ERROR"):
        assert _dispatch_recovery_flags(event) == (False, True)
    for event in (
        "ACKNOWLEDGED",
        "REJECTED",
        "LOOKUP_CONFIRMED_ORDER",
        "LOOKUP_CONFIRMED_ABSENT",
    ):
        assert _dispatch_recovery_flags(event) == (False, False)


def test_entry_intent_uses_shared_identity_and_entry_purpose() -> None:
    decision_hash = "a" * 64
    key = entry_intent_idempotency_key(decision_hash)
    command = ExecutionCommand(
        kind=CommandKind.SUBMIT_ENTRY,
        idempotency_key=key,
        quantity=2,
        maximum_limit_price=Decimal("100"),
        order_type="LIMIT",
        time_in_force="DAY",
    )
    expected_id = stable_id(f"intent:{key}")
    session = _FakeSession([_Result(scalar=expected_id)])

    intent_id = _ensure_intent(  # type: ignore[arg-type]
        session, plan_id=uuid.uuid4(), command=command, created_at=NOW
    )

    assert intent_id == expected_id
    insert_parameters = session.calls[0][1]
    assert insert_parameters["purpose"] == "ENTRY"
    assert insert_parameters["key"] == key
    assert insert_parameters["client_order_id"] == client_order_id_for(key)


def test_submission_state_replay_only_moves_forward_from_outboxed() -> None:
    session = _FakeSession(
        [
            _Result(mapping={"state": "OUTBOXED", "event_version": 3}),
            _Result(mapping={"state": "OUTBOXED", "event_version": 3}),
        ]
    )

    _ensure_submission_states(session, uuid.uuid4(), NOW)  # type: ignore[arg-type]

    inserts = [call for call in session.calls if "INSERT INTO order_intent_events" in call[0]]
    assert len(inserts) == 1
    assert inserts[0][1]["state"] == "SUBMITTING"
    assert all(call[1].get("state") != "RISK_ACCEPTED" for call in session.calls)


def test_unfilled_terminal_execution_releases_plan_capacity() -> None:
    session = _FakeSession()
    plan_id = uuid.uuid4()
    execution = PaperExecution(
        setup_key="setup",
        plan_decision_hash="b" * 64,
        client_order_id="sta-v1-test",
        requested_quantity=2,
        state=PaperExecutionState.REJECTED,
    )

    _release_unfilled_terminal_plan(  # type: ignore[arg-type]
        session, plan_id, execution, NOW
    )

    update = next(call for call in session.calls if "UPDATE trade_plans" in call[0])
    assert update[1] == {"plan_id": plan_id, "state": "CLOSED"}


def test_complete_empty_position_snapshot_is_zero_not_missing() -> None:
    assert "COALESCE(item.quantity, 0)" in LATEST_POSITION_QUANTITY_SQL
    assert "LEFT JOIN paper_position_snapshot_items" in LATEST_POSITION_QUANTITY_SQL
    assert "candidate.is_complete = true" in LATEST_POSITION_QUANTITY_SQL


def test_protective_sell_observation_uses_only_validated_fields() -> None:
    session = _FakeSession()
    order = AlpacaPaperOrder(
        broker_order_id="order-1",
        client_order_id="sta-v1-protection",
        symbol="TEST",
        quantity=Decimal("2"),
        filled_quantity=Decimal("0"),
        side=PaperOrderSide.SELL,
        order_type="stop",
        time_in_force="gtc",
        status="accepted",
        limit_price=None,
        stop_price=Decimal("94.50"),
        submitted_at=NOW.isoformat(),
        filled_at=None,
        canceled_at=None,
    )

    _append_broker_order(  # type: ignore[arg-type]
        session, intent_id=uuid.uuid4(), order=order, observed_at=NOW
    )

    parameters = session.calls[0][1]
    assert parameters["side"] == "SELL"
    assert parameters["status"] == "ACCEPTED"
    assert "secret" not in str(parameters).lower()
