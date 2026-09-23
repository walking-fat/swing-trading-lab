from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from swing_trading_assistant.brokers import (
    AlpacaPaperOrder,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    PaperExitCommand,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    new_paper_exit,
)
from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    canonical_hash,
)
from swing_trading_assistant.persistence.paper_exit import (
    ALL_EVENT_EXIT_DISPATCHES_SQL,
    OUTSTANDING_EXIT_DISPATCHES_SQL,
    RECOVERABLE_EXITS_SQL,
    PostgresPaperExitJournal,
    _action_idempotency_key,
    _action_snapshot,
    _dispatch_value,
    _exit_snapshot,
    _hydrate_action,
    _hydrate_exit,
    _outcome_event_type,
    _validate_exit_command,
    _validate_exit_transition,
    _validate_transition_actions,
    _verify_exit_event_chain,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitBrokerAction,
    ExitBrokerActionKind,
    ExitDispatchOutcome,
    ExitOrderIdentity,
    PaperExitJournal,
)

NOW = datetime(2026, 9, 2, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize("event_count", [1, 100])
@pytest.mark.parametrize("corruption", [None, "missing", "extra", "reordered", "action"])
def test_chain_members_batched_without_skipping_integrity(event_count, corruption):
    plan = _plan()
    snapshot = _exit_snapshot(new_paper_exit(plan))
    exit_hash = canonical_hash(snapshot)
    rows, commands, actions = [], [], []
    previous = None
    for version in range(1, event_count + 1):
        identity = uuid.uuid4()
        command_hashes = ["first", "second"]
        action_hashes = ["action"]
        rows.append({
            "id": identity, "plan_decision_hash": plan.decision_hash,
            "event_version": version, "phase": snapshot["phase"],
            "previous_exit_hash": previous, "exit_hash": exit_hash,
            "exit_snapshot": snapshot, "command_hashes": command_hashes,
            "action_hashes": action_hashes, "discrepancy_codes": [],
            "transition_hash": canonical_hash({
                "previous_exit_hash": previous, "exit_hash": exit_hash,
                "command_hashes": command_hashes, "action_hashes": action_hashes,
                "discrepancy_codes": [],
            }),
        })
        commands.extend({"exit_event_id": identity, "command_hash": value}
                        for value in command_hashes)
        actions.append({"exit_event_id": identity, "action_hash": "action"})
        previous = exit_hash
    if corruption == "missing":
        commands.pop(0)
    elif corruption == "extra":
        commands.append(commands[0])
    elif corruption == "reordered":
        commands[0], commands[1] = commands[1], commands[0]
    elif corruption == "action":
        actions[0] = dict(actions[0], action_hash="different")
    session = Mock()
    results = [Mock(), Mock(), Mock()]
    results[0].mappings.return_value.all.return_value = rows
    results[1].mappings.return_value = commands
    results[2].mappings.return_value = actions
    session.execute.side_effect = results
    if corruption:
        with pytest.raises(PersistenceConflict, match="members do not verify"):
            _verify_exit_event_chain(session, uuid.uuid4(), plan)
    else:
        _verify_exit_event_chain(session, uuid.uuid4(), plan)
    assert session.execute.call_count == 3


def _plan() -> PaperTradePlan:
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        portfolio="CHAMPION_PAPER",
        symbol="AAPL",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("10000"),
        settled_unreserved_cash=Decimal("1000"),
        risk_budget=Decimal("50"),
        notional_cap=Decimal("1000"),
        sizing_risk_per_share=Decimal("10"),
        quantity=5,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
        pullback_low=Decimal("91"),
        planned_risk=Decimal("50"),
        maximum_notional=Decimal("500"),
        valid_from=NOW,
        expires_at=datetime(2026, 9, 3, 18, 0, tzinfo=UTC),
        exit_lifecycle=ExitLifecycle(
            initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
            initial_stop="90",
            pullback_low="91",
            first_target_r_multiple="1.50",
            first_reduction_fraction="0.50_FLOOR",
            runner_floor="ACTUAL_ENTRY",
            runner_trailing_atr_multiple="2.00",
            fixed_atr14="5.00",
            time_exit_holding_day=10,
            after_hours_disabled=True,
        ),
        setup_key="champion:exit:persistence",
        decision_hash="b" * 64,
    )


def _first_reduction_command() -> PaperExitCommand:
    key = f"paper-exit:{'b' * 64}:FIRST_REDUCTION:2:2:none"
    return PaperExitCommand(
        command_id=client_order_id_for(key),
        idempotency_key=key,
        kind=PaperExitCommandKind.FIRST_REDUCTION,
        symbol="AAPL",
        quantity=2,
        reduce_only=True,
        required_protective_release_quantity=2,
        maximum_aggregate_sell_quantity=5,
    )


def _first_reduction_actions() -> tuple[ExitBrokerAction, ...]:
    command = _first_reduction_command()
    old_stop = ExitOrderIdentity(
        broker_order_id="broker-old-stop",
        client_order_id="sta-v1-old-stop",
        symbol="AAPL",
        quantity=5,
        filled_quantity=0,
        side=PaperOrderSide.SELL,
        order_type="stop",
        time_in_force="gtc",
        stop_price=Decimal("90"),
    )
    cancel_key = f"{command.idempotency_key}:cancel:{old_stop.client_order_id}"
    restore_key = f"{command.idempotency_key}:restore-protection:{old_stop.client_order_id}:3:90"
    return (
        ExitBrokerAction(
            action_id=client_order_id_for(cancel_key),
            kind=ExitBrokerActionKind.CANCEL_ORDER,
            command_id=command.command_id,
            cancel_identity=old_stop,
        ),
        ExitBrokerAction(
            action_id=client_order_id_for(restore_key),
            kind=ExitBrokerActionKind.SUBMIT_STOP_SELL,
            command_id=command.command_id,
            request=PaperOrderRequest(
                symbol="AAPL",
                quantity=3,
                side=PaperOrderSide.SELL,
                order_type=PaperOrderType.STOP,
                time_in_force=PaperTimeInForce.GTC,
                idempotency_key=restore_key,
                stop_price=Decimal("90"),
            ),
        ),
        ExitBrokerAction(
            action_id=command.command_id,
            kind=ExitBrokerActionKind.SUBMIT_MARKET_SELL,
            command_id=command.command_id,
            request=PaperOrderRequest(
                symbol="AAPL",
                quantity=2,
                side=PaperOrderSide.SELL,
                order_type=PaperOrderType.MARKET,
                time_in_force=PaperTimeInForce.DAY,
                idempotency_key=command.idempotency_key,
            ),
        ),
    )


def test_exit_snapshot_round_trips_with_hash_verification() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    snapshot = _exit_snapshot(exit)
    hydrated = _hydrate_exit(snapshot, canonical_hash(snapshot), plan)
    assert hydrated == exit


def test_legacy_exit_hash_is_unchanged_and_v1_reader_preserves_separate_clock() -> None:
    from swing_trading_assistant.execution.paper_exit import last_full_trade_observation

    plan = _plan()
    legacy = replace(new_paper_exit(plan), last_observed_at=NOW)
    snapshot = _exit_snapshot(legacy)
    assert "observation_evidence_version" not in snapshot
    assert "last_full_trade_observed_at" not in snapshot
    hydrated = _hydrate_exit(snapshot, canonical_hash(snapshot), plan)
    assert _exit_snapshot(hydrated) == snapshot
    assert last_full_trade_observation(hydrated) == NOW
    versioned = replace(legacy, observation_evidence_version=1,
                        last_full_trade_observed_at=None)
    raw = _exit_snapshot(versioned)
    hydrated_v1 = _hydrate_exit(raw, canonical_hash(raw), plan)
    assert hydrated_v1 == versioned
    assert last_full_trade_observation(hydrated_v1) is None
    versioned = replace(versioned, last_full_trade_observed_at=NOW)
    raw = _exit_snapshot(versioned)
    assert _hydrate_exit(raw, canonical_hash(raw), plan) == versioned


@pytest.mark.parametrize("version", [True, False, 0, 2, "1"])
def test_versioned_exit_reader_rejects_unknown_or_coerced_versions(version) -> None:
    plan = _plan()
    raw = _exit_snapshot(new_paper_exit(plan))
    raw.update(observation_evidence_version=version, last_full_trade_observed_at=None)
    with pytest.raises(PersistenceConflict):
        _hydrate_exit(raw, canonical_hash(raw), plan)


def test_corrupt_exit_snapshot_fails_closed() -> None:
    plan = _plan()
    snapshot = _exit_snapshot(new_paper_exit(plan))
    stored_hash = canonical_hash(snapshot)
    snapshot["symbol"] = "MSFT"
    with pytest.raises(PersistenceConflict, match="does not verify"):
        _hydrate_exit(snapshot, stored_hash, plan)


def test_exit_command_preserves_deterministic_identity_and_sell_constraints() -> None:
    command = _first_reduction_command()
    _validate_exit_command(command)
    invalid_key = f"paper-exit:{'b' * 64}:FIRST_REDUCTION:2:1:none"
    with pytest.raises(PersistenceConflict, match="protective-release"):
        _validate_exit_command(
            replace(
                command,
                command_id=client_order_id_for(invalid_key),
                idempotency_key=invalid_key,
                required_protective_release_quantity=1,
            )
        )


def test_sent_exit_dispatch_is_lookup_only_after_restart() -> None:
    dispatch = _dispatch_value(
        uuid.uuid4(),
        _first_reduction_actions()[0],
        "SENT",
        "PENDING",
        allow_terminal=False,
    )
    assert not dispatch.should_dispatch
    assert dispatch.requires_lookup


def test_every_derived_action_has_a_distinct_durable_identity() -> None:
    command = _first_reduction_command()
    actions = _first_reduction_actions()
    _validate_transition_actions((command,), actions)
    keys = tuple(_action_idempotency_key(action, command) for action in actions)
    assert len(keys) == len(set(keys)) == 3
    assert tuple(action.action_id for action in actions) == tuple(
        client_order_id_for(key) for key in keys
    )


def test_exit_action_snapshot_round_trips_and_corruption_fails_closed() -> None:
    action = _first_reduction_actions()[1]
    snapshot = _action_snapshot(action)
    action_hash = canonical_hash(snapshot)
    assert _hydrate_action(snapshot, action_hash) == action
    snapshot["action_id"] = "changed"
    with pytest.raises(PersistenceConflict, match="does not verify"):
        _hydrate_action(snapshot, action_hash)


def test_terminal_predecessor_is_recovered_non_actionable() -> None:
    dispatch = _dispatch_value(
        uuid.uuid4(),
        _first_reduction_actions()[0],
        "LOOKUP_CONFIRMED_ORDER",
        "PENDING",
        allow_terminal=True,
    )
    assert not dispatch.should_dispatch
    assert not dispatch.requires_lookup


def test_rejected_dispatch_is_never_blindly_reposted_after_restart() -> None:
    dispatch = _dispatch_value(
        uuid.uuid4(),
        _first_reduction_actions()[-1],
        "REJECTED",
        "PENDING",
        allow_terminal=True,
    )
    assert not dispatch.should_dispatch
    assert dispatch.requires_lookup


def test_absent_submission_stays_recoverable_until_emergency_exit_is_journaled() -> None:
    dispatch = _dispatch_value(
        uuid.uuid4(),
        _first_reduction_actions()[-1],
        "LOOKUP_CONFIRMED_ABSENT",
        "PENDING",
        allow_terminal=True,
    )
    assert not dispatch.should_dispatch
    assert dispatch.requires_lookup


def test_absent_cancel_is_a_safe_terminal_predecessor() -> None:
    dispatch = _dispatch_value(
        uuid.uuid4(),
        _first_reduction_actions()[0],
        "LOOKUP_CONFIRMED_ABSENT",
        "PENDING",
        allow_terminal=True,
    )
    assert not dispatch.should_dispatch
    assert not dispatch.requires_lookup


def test_lookup_outcomes_map_to_append_only_attempt_events() -> None:
    assert _outcome_event_type(ExitDispatchOutcome.LOOKUP_ACKNOWLEDGED) == "LOOKUP_CONFIRMED_ORDER"
    assert _outcome_event_type(ExitDispatchOutcome.LOOKUP_CONFIRMED_REJECTED) == "REJECTED"
    assert (
        _outcome_event_type(ExitDispatchOutcome.LOOKUP_CONFIRMED_ABSENT)
        == "LOOKUP_CONFIRMED_ABSENT"
    )
    assert _outcome_event_type(ExitDispatchOutcome.LOOKUP_UNRESOLVED) == "ERROR"


def test_same_observation_emergency_fallback_is_a_valid_state_transition() -> None:
    plan = _plan()
    runner_key = f"paper-exit:{plan.decision_hash}:RAISE_RUNNER_STOP:5:5:100"
    previous = replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.RUNNER_STOP_PENDING,
        pending_command_id=client_order_id_for(runner_key),
        pending_runner_stop=Decimal("100"),
        last_observed_at=NOW,
    )
    emergency_key = f"paper-exit:{plan.decision_hash}:EMERGENCY_EXIT:5:0:none"
    emergency = PaperExitCommand(
        command_id=client_order_id_for(emergency_key),
        idempotency_key=emergency_key,
        kind=PaperExitCommandKind.EMERGENCY_EXIT,
        symbol=plan.symbol,
        quantity=5,
        reduce_only=True,
        required_protective_release_quantity=0,
        maximum_aggregate_sell_quantity=5,
    )
    transition = PaperExitTransition(
        replace(
            previous,
            phase=PaperExitPhase.FULL_EXIT_PENDING,
            pending_command_id=emergency.command_id,
            pending_runner_stop=None,
            pending_full_exit_kind=PaperExitCommandKind.EMERGENCY_EXIT,
            pending_full_exit_quantity=5,
        ),
        (emergency,),
    )

    _validate_exit_transition(plan, previous, transition)


def test_exit_recovery_queries_include_all_command_kinds_and_strict_attempt_state() -> None:
    assert "paper_exit_events" in RECOVERABLE_EXITS_SQL
    assert "latest.phase <> 'CLOSED'" in RECOVERABLE_EXITS_SQL
    assert "CAST(:decision_hash AS text) IS NULL" in RECOVERABLE_EXITS_SQL
    assert "paper_exit_commands" in OUTSTANDING_EXIT_DISPATCHES_SQL
    assert "paper_exit_actions" in OUTSTANDING_EXIT_DISPATCHES_SQL
    assert "latest.event_type IS NULL" not in ALL_EVENT_EXIT_DISPATCHES_SQL
    assert (
        "latest.event_type IN ('SENT', 'REJECTED', 'UNKNOWN', 'ERROR')"
        in OUTSTANDING_EXIT_DISPATCHES_SQL
    )
    assert "latest.event_type = 'LOOKUP_CONFIRMED_ABSENT'" in (OUTSTANDING_EXIT_DISPATCHES_SQL)
    assert "latest.event_type = 'LOOKUP_CONFIRMED_ABSENT'" not in (ALL_EVENT_EXIT_DISPATCHES_SQL)
    for kind in PaperExitCommandKind:
        assert f"command.kind = '{kind.value}'" not in OUTSTANDING_EXIT_DISPATCHES_SQL


def test_journal_exposes_initialization_transition_sent_outcome_and_recovery() -> None:
    expected = {
        "initialize_exit",
        "journal_transition",
        "mark_dispatch_sent",
        "record_dispatch_outcome",
        "record_broker_observation",
        "record_broker_fill",
        "list_recoverable_exits",
        "get_exit",
    }
    assert expected.issubset(dir(PostgresPaperExitJournal))
    journal = object.__new__(PostgresPaperExitJournal)
    assert isinstance(journal, PaperExitJournal)
    assert new_paper_exit(_plan()).phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL


def test_ps_025_later_terminal_exit_observation_is_journaled_before_allowlisting() -> None:
    intent_id = uuid.uuid4()

    class Result:
        def __init__(self, value: object = None) -> None:
            self.value = value

        def mappings(self) -> Result:
            return self

        def one_or_none(self) -> object:
            return self.value

        def one(self) -> object:
            return self.value

    class Session:
        def __init__(self) -> None:
            self.state = "SUBMITTING"
            self.version = 4
            self.observed_statuses: list[str] = []
            self.intent_states: list[str] = []

        def execute(self, statement: object, params: dict[str, object] | None = None) -> Result:
            sql = str(statement)
            values = params or {}
            if "SELECT intent.id, intent.purpose, instrument.symbol" in sql:
                return Result(
                    {
                        "id": intent_id,
                        "purpose": "EXIT_SUBMIT_MARKET_SELL",
                        "symbol": "AAPL",
                    }
                )
            if "INSERT INTO paper_order_observations" in sql:
                self.observed_statuses.append(str(values["status"]))
                return Result()
            if "SELECT state, event_version FROM order_intent_events" in sql:
                return Result({"state": self.state, "event_version": self.version})
            if "INSERT INTO order_intent_events" in sql:
                self.state = str(values["state"])
                self.version = int(values["version"])
                self.intent_states.append(self.state)
                return Result()
            raise AssertionError(f"unexpected SQL: {sql}")

    class Begin:
        def __init__(self, session: Session) -> None:
            self.session = session

        def __enter__(self) -> Session:
            return self.session

        def __exit__(self, *_: object) -> None:
            return None

    class Factory:
        def __init__(self) -> None:
            self.session = Session()

        def begin(self) -> Begin:
            return Begin(self.session)

    factory = Factory()
    journal = PostgresPaperExitJournal(factory)  # type: ignore[arg-type]
    common = {
        "broker_order_id": "broker-exit",
        "client_order_id": client_order_id_for("paper-exit:later-terminal"),
        "symbol": "AAPL",
        "quantity": Decimal("2"),
        "filled_quantity": Decimal("0"),
        "side": PaperOrderSide.SELL,
        "order_type": "market",
        "time_in_force": "day",
        "limit_price": None,
        "stop_price": None,
        "submitted_at": NOW.isoformat(),
        "filled_at": None,
        "canceled_at": None,
    }
    journal.record_broker_observation(
        broker_order=AlpacaPaperOrder(status="accepted", **common),  # type: ignore[arg-type]
        observed_at=NOW,
    )
    assert factory.session.intent_states == []
    journal.record_broker_observation(
        broker_order=AlpacaPaperOrder(
            status="filled",
            filled_quantity=Decimal("2"),
            **{key: value for key, value in common.items() if key != "filled_quantity"},
        ),  # type: ignore[arg-type]
        observed_at=NOW,
    )
    assert factory.session.observed_statuses == ["ACCEPTED", "FILLED"]
    assert factory.session.intent_states == ["ACKNOWLEDGED", "FILLED"]
