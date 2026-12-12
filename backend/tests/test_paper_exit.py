from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution import (
    EntryFillFact,
    EntryIntentStatus,
    ExitObservation,
    PaperExit,
    PaperExitCommandKind,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.strategy.champion_v1 import Regime

NOW = datetime(2026, 9, 2, 18, 0, tzinfo=UTC)


def _plan(*, quantity: int = 5) -> PaperTradePlan:
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        portfolio="CHAMPION_PAPER",
        symbol="AAPL",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("10000"),
        settled_unreserved_cash=Decimal("1000"),
        risk_budget=Decimal("25"),
        notional_cap=Decimal("1000"),
        sizing_risk_per_share=Decimal("10"),
        quantity=quantity,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
        pullback_low=Decimal("91"),
        planned_risk=Decimal(quantity * 10),
        maximum_notional=Decimal(quantity * 100),
        valid_from=datetime(2026, 9, 2, 14, 0, tzinfo=UTC),
        expires_at=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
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
        setup_key="champion:exit:one",
        decision_hash="b" * 64,
    )


def _fills(*values: tuple[int, str]) -> tuple[EntryFillFact, ...]:
    return tuple(
        EntryFillFact(
            fill_id=f"fill-{index}",
            quantity=quantity,
            price=Decimal(price),
            filled_at=NOW - timedelta(seconds=10 - index),
        )
        for index, (quantity, price) in enumerate(values, start=1)
    )


def _observation(
    *,
    plan: PaperTradePlan,
    observed_at: datetime = NOW,
    entry_status: EntryIntentStatus = EntryIntentStatus.FILLED,
    entry_fills: tuple[EntryFillFact, ...] | None = None,
    position: int | None = None,
    available: int = 0,
    open_sells: int | None = None,
    protected: int | None = None,
    stop: Decimal | None = Decimal("90"),
    last_trade: Decimal = Decimal("100"),
    regular_session_open: bool = True,
    protective_triggered: bool = False,
    emergency: bool = False,
    event_exit: bool = False,
    holding_day: int = 1,
    reduction_filled: int = 0,
    reduction_id: str | None = None,
    reduction_terminal: bool = False,
    runner_stop_id: str | None = None,
    runner_stop_terminal: bool = False,
    full_exit_id: str | None = None,
    full_exit_terminal: bool = False,
    highest_close: Decimal | None = Decimal("105"),
    broker_age_seconds: int = 1,
    market_current: bool = True,
    setup_key: str | None = None,
) -> ExitObservation:
    selected_fills = entry_fills if entry_fills is not None else _fills((2, "99"), (3, "100"))
    filled_quantity = sum(fill.quantity for fill in selected_fills)
    current_position = filled_quantity if position is None else position
    selected_open_sells = current_position if open_sells is None else open_sells
    selected_protected = current_position if protected is None else protected
    return ExitObservation(
        setup_key=setup_key or plan.setup_key,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        observed_at=observed_at,
        broker_observed_at=observed_at - timedelta(seconds=broker_age_seconds),
        broker_snapshot_complete=True,
        event_snapshot_current=True,
        market_snapshot_current=market_current,
        regular_session_open=regular_session_open,
        entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
        entry_intent_status=entry_status,
        entry_fills=selected_fills,
        broker_position_quantity=current_position,
        broker_available_long_quantity=available,
        aggregate_open_sell_quantity=selected_open_sells,
        confirmed_protective_quantity=selected_protected,
        confirmed_stop=stop,
        protective_triggered_or_filled=protective_triggered,
        emergency_exit_required=emergency,
        mandatory_event_exit_due=event_exit,
        holding_day=holding_day,
        last_trade=last_trade,
        last_trade_at=observed_at - timedelta(seconds=1),
        highest_complete_close=highest_close,
        highest_complete_close_at=observed_at - timedelta(hours=18),
        first_reduction_filled_quantity=reduction_filled,
        first_reduction_client_order_id=reduction_id,
        first_reduction_order_terminal=reduction_terminal,
        runner_stop_client_order_id=runner_stop_id,
        runner_stop_order_terminal=runner_stop_terminal,
        full_exit_client_order_id=full_exit_id,
        full_exit_order_terminal=full_exit_terminal,
    )


def _frozen_exit(plan: PaperTradePlan) -> PaperExit:
    initial = new_paper_exit(plan)
    transition = apply_exit_observation(initial, plan, _observation(plan=plan))
    assert transition.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    return transition.exit


def test_entry_values_freeze_only_after_entry_intent_is_terminal() -> None:
    plan = _plan()
    initial = new_paper_exit(plan)
    partial_fills = _fills((2, "99"))
    working = apply_exit_observation(
        initial,
        plan,
        _observation(
            plan=plan,
            entry_status=EntryIntentStatus.WORKING,
            entry_fills=partial_fills,
            position=2,
            open_sells=2,
            protected=2,
            last_trade=Decimal("100"),
        ),
    )
    assert working.exit.actual_entry is None
    assert working.exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL

    terminal = apply_exit_observation(
        working.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            entry_fills=_fills((2, "99"), (3, "100")),
        ),
    )
    assert terminal.exit.actual_entry == Decimal("99.6")
    assert terminal.exit.initial_risk == Decimal("9.6")
    assert terminal.exit.first_target == Decimal("114.00")
    assert terminal.commands == ()


def test_unfilled_working_entry_is_not_mistaken_for_a_closed_position() -> None:
    plan = _plan()
    transition = apply_exit_observation(
        new_paper_exit(plan),
        plan,
        _observation(
            plan=plan,
            entry_status=EntryIntentStatus.WORKING,
            entry_fills=(),
            position=0,
            available=0,
            open_sells=0,
            protected=0,
            stop=None,
        ),
    )
    assert transition.exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL
    assert transition.commands == ()


def test_provisional_target_cancels_working_remainder_before_freeze() -> None:
    plan = _plan()
    partial_fills = _fills((2, "99"))
    transition = apply_exit_observation(
        new_paper_exit(plan),
        plan,
        _observation(
            plan=plan,
            entry_status=EntryIntentStatus.WORKING,
            entry_fills=partial_fills,
            position=2,
            open_sells=2,
            protected=2,
            last_trade=Decimal("113"),
        ),
    )
    assert transition.exit.phase is PaperExitPhase.ENTRY_CANCEL_PENDING
    assert transition.exit.actual_entry is None
    assert len(transition.commands) == 1
    assert transition.commands[0].kind is PaperExitCommandKind.CANCEL_ENTRY_REMAINDER
    assert transition.commands[0].quantity == 3


def test_ps_014_odd_share_reduction_releases_capacity_and_larger_half_runs() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    reduction = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            last_trade=Decimal("114"),
            available=0,
            open_sells=5,
            protected=5,
        ),
    )
    assert reduction.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    command = reduction.commands[0]
    assert command.kind is PaperExitCommandKind.FIRST_REDUCTION
    assert command.quantity == 2
    assert command.required_protective_release_quantity == 2
    assert command.maximum_aggregate_sell_quantity == 5
    assert command.command_id == client_order_id_for(command.idempotency_key)

    confirmed = apply_exit_observation(
        reduction.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=3,
            available=0,
            open_sells=3,
            protected=3,
            reduction_filled=2,
            reduction_id=command.command_id,
            highest_close=Decimal("110"),
        ),
    )
    assert confirmed.exit.first_reduction_filled_quantity == 2
    assert confirmed.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
    runner_command = confirmed.commands[0]
    assert runner_command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
    assert runner_command.quantity == 3
    assert runner_command.stop_price == Decimal("100.00")


def test_one_share_goes_directly_to_runner_without_sell_reduction() -> None:
    plan = _plan()
    one_fill = _fills((1, "99"))
    frozen = apply_exit_observation(
        new_paper_exit(plan),
        plan,
        _observation(
            plan=plan,
            entry_status=EntryIntentStatus.CANCELED,
            entry_fills=one_fill,
            position=1,
            open_sells=1,
            protected=1,
            last_trade=Decimal("100"),
        ),
    ).exit
    transition = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            entry_status=EntryIntentStatus.CANCELED,
            entry_fills=one_fill,
            position=1,
            open_sells=1,
            protected=1,
            last_trade=Decimal("113"),
            highest_close=Decimal("110"),
        ),
    )
    assert transition.exit.first_reduction_quantity == 0
    assert all(
        command.kind is not PaperExitCommandKind.FIRST_REDUCTION
        for command in transition.commands
    )
    assert transition.commands[0].kind is PaperExitCommandKind.RAISE_RUNNER_STOP


def test_runner_stop_confirmation_and_later_close_can_never_lower_it() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    reduction = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            last_trade=Decimal("114"),
        ),
    )
    reduction_command = reduction.commands[0]
    runner_pending = apply_exit_observation(
        reduction.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=3,
            open_sells=3,
            protected=3,
            reduction_filled=2,
            reduction_id=reduction_command.command_id,
            highest_close=Decimal("110"),
        ),
    )
    runner_command = runner_pending.commands[0]
    confirmed = apply_exit_observation(
        runner_pending.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=3),
            position=3,
            open_sells=3,
            protected=3,
            stop=Decimal("100"),
            reduction_filled=2,
            reduction_id=reduction_command.command_id,
            runner_stop_id=runner_command.command_id,
            highest_close=Decimal("110"),
        ),
    )
    assert confirmed.exit.phase is PaperExitPhase.RUNNER
    assert confirmed.exit.previous_confirmed_stop == Decimal("100")
    assert confirmed.commands == ()

    unchanged = apply_exit_observation(
        confirmed.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=4),
            position=3,
            open_sells=3,
            protected=3,
            stop=Decimal("100"),
            reduction_filled=2,
            reduction_id=reduction_command.command_id,
            highest_close=Decimal("109"),
        ),
    )
    assert unchanged.exit.phase is PaperExitPhase.RUNNER
    assert unchanged.commands == ()

    raised = apply_exit_observation(
        unchanged.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=5),
            position=3,
            open_sells=3,
            protected=3,
            stop=Decimal("100"),
            reduction_filled=2,
            reduction_id=reduction_command.command_id,
            highest_close=Decimal("113"),
        ),
    )
    assert raised.commands[0].kind is PaperExitCommandKind.RAISE_RUNNER_STOP
    assert raised.commands[0].stop_price == Decimal("103.00")


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"protective_triggered": True, "emergency": True, "event_exit": True},
            None,
        ),
        ({"emergency": True, "event_exit": True}, PaperExitCommandKind.EMERGENCY_EXIT),
        ({"event_exit": True, "holding_day": 10}, PaperExitCommandKind.EVENT_EXIT),
        ({"holding_day": 10}, PaperExitCommandKind.TIME_EXIT),
    ],
)
def test_ps_016_exit_precedence(
    changes: dict[str, object], expected: PaperExitCommandKind | None
) -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    observed_at = datetime(2026, 9, 2, 19, 46, tzinfo=UTC)
    transition = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=observed_at,
            last_trade=Decimal("120"),
            **changes,  # type: ignore[arg-type]
        ),
    )
    if expected is None:
        assert transition.exit.phase is PaperExitPhase.PROTECTIVE_EXIT_PENDING
        assert transition.commands == ()
    else:
        assert transition.commands[0].kind is expected


def test_after_hours_emits_no_target_or_runner_sell() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    transition = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            last_trade=Decimal("120"),
            regular_session_open=False,
            event_exit=True,
            holding_day=10,
        ),
    )
    assert transition.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    assert transition.commands == ()


def test_ps_009_protective_exit_partial_then_flat_closes_without_another_sell() -> None:
    plan = _plan()
    pending = apply_exit_observation(
        _frozen_exit(plan),
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            position=2,
            protective_triggered=True,
            last_trade=Decimal("89"),
        ),
    )
    assert pending.exit.phase is PaperExitPhase.PROTECTIVE_EXIT_PENDING
    assert pending.commands == ()
    closed = apply_exit_observation(
        pending.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=0,
            stop=None,
            protective_triggered=True,
            last_trade=Decimal("88"),
        ),
    )
    assert closed.exit.phase is PaperExitPhase.CLOSED
    assert closed.discrepancy_codes == ()
    assert closed.commands == ()
    assert apply_exit_observation(closed.exit, plan, _observation(plan=plan)).exit == closed.exit


def test_full_exit_requires_its_immutable_order_id_before_position_can_fall() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    requested = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            event_exit=True,
        ),
    )
    command = requested.commands[0]
    mismatched = apply_exit_observation(
        requested.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=2,
            open_sells=2,
            protected=2,
            full_exit_id="different-order-id",
        ),
    )
    assert mismatched.exit.phase is PaperExitPhase.QUARANTINED
    assert "FULL_EXIT_ORDER_ID_MISMATCH" in mismatched.discrepancy_codes

    closed = apply_exit_observation(
        requested.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=0,
            available=0,
            open_sells=0,
            protected=0,
            stop=None,
            full_exit_id=command.command_id,
        ),
    )
    assert closed.exit.phase is PaperExitPhase.CLOSED

    partially_filled = apply_exit_observation(
        requested.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=2),
            position=2,
            open_sells=2,
            protected=2,
            full_exit_id=command.command_id,
        ),
    )
    regressed = apply_exit_observation(
        partially_filled.exit,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=3),
            position=3,
            open_sells=3,
            protected=3,
            full_exit_id=command.command_id,
        ),
    )
    assert regressed.exit.phase is PaperExitPhase.QUARANTINED
    assert "BROKER_POSITION_INCREASED_DURING_EXIT" in regressed.discrepancy_codes


def test_stale_mismatched_and_overcommitted_facts_quarantine_without_commands() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    cases = (
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            broker_age_seconds=6,
        ),
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            setup_key="wrong-setup",
        ),
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            available=0,
            open_sells=6,
            protected=5,
        ),
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            entry_fills=_fills((5, "99")),
        ),
    )
    for observation in cases:
        transition = apply_exit_observation(frozen, plan, observation)
        assert transition.exit.phase is PaperExitPhase.QUARANTINED
        assert transition.commands == ()


def test_commands_and_state_are_immutable() -> None:
    plan = _plan()
    frozen = _frozen_exit(plan)
    transition = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            last_trade=Decimal("114"),
        ),
    )
    with pytest.raises(FrozenInstanceError):
        transition.commands[0].quantity = 99  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        transition.exit.phase = PaperExitPhase.CLOSED  # type: ignore[misc]


def test_ps_078_working_first_reduction_sell_is_exit_in_progress() -> None:
    """2026-10-02 NVDA race: the reduction market sell was still NEW one cycle later.

    After cancel/replace the runner stop covers only the runner; the reduction
    quantity is covered by its own working market sell, not a stop. W-42 (A):
    inside PLANNED_EXIT_SELL_WINDOW that is exit progress, not
    UNPROTECTED_POSITION, so the observation advances and is journalable.
    Without the sell's submission facts (or after the window) the generic
    protection check still derives the unstamped quarantine it always did.
    """
    from dataclasses import replace

    from swing_trading_assistant.execution.paper_exit import (
        PLANNED_EXIT_SELL_WINDOW,
        first_reduction_sell_covers_unprotected,
    )

    plan = _plan()
    frozen = _frozen_exit(plan)
    reduction = apply_exit_observation(
        frozen,
        plan,
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=1),
            last_trade=Decimal("114"),
            open_sells=5,
            protected=5,
        ),
    )
    assert reduction.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    command = reduction.commands[0]
    submitted = NOW + timedelta(seconds=2)

    def working_at(seconds: int, **changes: object):
        return replace(
            _observation(
                plan=plan,
                observed_at=NOW + timedelta(seconds=seconds),
                position=5,
                open_sells=5,
                protected=3,
                reduction_filled=0,
                reduction_id=command.command_id,
            ),
            **{
                "first_reduction_open_quantity": 2,
                "first_reduction_submitted_at": submitted,
                **changes,
            },
        )

    working = apply_exit_observation(reduction.exit, plan, working_at(40))
    assert first_reduction_sell_covers_unprotected(reduction.exit, working_at(40))
    assert working.discrepancy_codes == ()
    assert working.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    assert working.exit.last_observed_at == NOW + timedelta(seconds=40)
    assert working.commands == ()

    # The pre-W-42 shape (no sell facts) and a spent window stay unprotected.
    window = int(PLANNED_EXIT_SELL_WINDOW.total_seconds())
    for observation in (
        working_at(40, first_reduction_open_quantity=0, first_reduction_submitted_at=None),
        working_at(3 + window),
    ):
        quarantined = apply_exit_observation(reduction.exit, plan, observation)
        assert quarantined.exit.phase is PaperExitPhase.QUARANTINED
        assert "UNPROTECTED_POSITION" in quarantined.discrepancy_codes
        assert quarantined.exit.last_observed_at == reduction.exit.last_observed_at
        assert quarantined.commands == ()
