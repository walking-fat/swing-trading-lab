"""W-42 (A, B): the FIRST_REDUCTION in-progress window and its terminal restore predicate.

A +1.5 R reduction of P shares cancels the stop, re-places a residual stop for
P - q and sends a MARKET DAY sell for q = P // 2. While that sell works the q
shares are exiting (EXIT_IN_PROGRESS, PS-078 NVDA 2026-10-02), not unprotected.
When it ends canceled, expired or rejected with q - f shares unsold, those shares
have no stop: the restore predicate says so, and only then.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_exit import NOW, _frozen_exit, _observation, _plan
from test_paper_exit_observation import NOW as OBSERVED
from test_paper_exit_observation import Broker, Events, Market, _fill, _order, _source
from test_paper_exit_observation import _plan as _observed_plan

from swing_trading_assistant.brokers import PaperOrderSide, client_order_id_for
from swing_trading_assistant.execution import (
    ExitObservation,
    PaperExit,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.execution.paper_exit import (
    PLANNED_EXIT_SELL_WINDOW,
    _observation_codes,
    first_reduction_protection_restore_required,
    first_reduction_sell_covers_unprotected,
    full_exit_protection_restore_required,
)
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

SUBMITTED = NOW + timedelta(seconds=2)


def _reducing() -> tuple[object, PaperExit, str]:
    """INITIAL_PROTECTION 5 @ 90 -> FIRST_REDUCTION_PENDING q=2 (residual stop 3)."""
    plan = _plan()
    reduction = apply_exit_observation(
        _frozen_exit(plan),
        plan,
        _observation(
            plan=plan, observed_at=NOW + timedelta(seconds=1), last_trade=Decimal("114"),
        ),
    )
    assert reduction.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    assert reduction.exit.first_reduction_quantity == 2
    return plan, reduction.exit, reduction.commands[0].command_id


def _reduction_facts(
    plan,
    command_id: str | None,
    *,
    seconds: int = 40,
    filled: int = 0,
    working: bool = True,
    available: int | None = None,
    open_sells: int | None = None,
    protected: int = 3,
    stop: Decimal | None = Decimal("90"),
    submitted_at=SUBMITTED,
    open_quantity: int | None = None,
) -> ExitObservation:
    position = 5 - filled
    unsold = 2 - filled
    return replace(
        _observation(
            plan=plan,
            observed_at=NOW + timedelta(seconds=seconds),
            position=position,
            available=(0 if working else unsold) if available is None else available,
            open_sells=(protected + (unsold if working else 0)) if open_sells is None
            else open_sells,
            protected=protected,
            stop=stop,
            reduction_filled=filled,
            reduction_id=command_id,
            reduction_terminal=not working,
        ),
        first_reduction_open_quantity=(unsold if working else 0) if open_quantity is None
        else open_quantity,
        first_reduction_submitted_at=submitted_at,
    )


# --- A: the in-progress window -----------------------------------------------------------


@pytest.mark.parametrize("filled", [0, 1])
def test_working_reduction_sell_is_in_progress_not_unprotected(filled) -> None:
    plan, exit, command_id = _reducing()
    observation = _reduction_facts(plan, command_id, filled=filled)
    assert first_reduction_sell_covers_unprotected(exit, observation)
    assert "UNPROTECTED_POSITION" not in _observation_codes(exit, plan, observation)
    transition = apply_exit_observation(exit, plan, observation)
    assert transition.discrepancy_codes == ()
    assert transition.commands == ()
    assert transition.exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    assert transition.exit.first_reduction_filled_quantity == filled
    assert transition.exit.last_observed_at == observation.observed_at


def test_reduction_window_is_bounded_with_the_same_clock_skew() -> None:
    plan, exit, command_id = _reducing()
    window = int(PLANNED_EXIT_SELL_WINDOW.total_seconds())
    inside = _reduction_facts(plan, command_id, seconds=2 + window)
    late = _reduction_facts(plan, command_id, seconds=3 + window)
    skewed = _reduction_facts(plan, command_id, seconds=40,
                              submitted_at=NOW + timedelta(seconds=45))
    too_skewed = _reduction_facts(plan, command_id, seconds=40,
                                  submitted_at=NOW + timedelta(seconds=46))
    assert first_reduction_sell_covers_unprotected(exit, inside)
    assert first_reduction_sell_covers_unprotected(exit, skewed)
    for observation in (late, too_skewed):
        assert not first_reduction_sell_covers_unprotected(exit, observation)
        assert "UNPROTECTED_POSITION" in _observation_codes(exit, plan, observation)


@pytest.mark.parametrize(
    "changes",
    [
        {"command_id": "someone-elses-sell"},  # Not this exit's journaled command.
        {"working": False},  # The sell already ended.
        {"open_quantity": 1},  # Does not cover exactly the uncovered shares.
        {"stop": Decimal("91")},  # Residual stop not at the last confirmed price.
        {"available": 1, "open_sells": 4},  # Free shares beside the sell.
        {"submitted_at": None},  # Unknown submission time.
        {"protected": 5, "open_quantity": 0},  # Nothing uncovered: not this window.
    ],
)
def test_anything_but_the_own_working_reduction_sell_stays_unprotected(changes) -> None:
    plan, exit, command_id = _reducing()
    values = {"command_id": command_id, **changes}
    observation = _reduction_facts(plan, values.pop("command_id"), **values)
    assert not first_reduction_sell_covers_unprotected(exit, observation)


def test_reduction_window_needs_the_reduction_phase() -> None:
    plan, exit, command_id = _reducing()
    observation = _reduction_facts(plan, command_id)
    held = replace(exit, phase=PaperExitPhase.INITIAL_PROTECTION, pending_command_id=None)
    assert not first_reduction_sell_covers_unprotected(held, observation)
    assert "UNPROTECTED_POSITION" in _observation_codes(held, plan, observation)


# --- B: the terminal reduction sell with shares left ------------------------------------


@pytest.mark.parametrize("filled", [0, 1])
def test_terminal_reduction_sell_with_uncovered_shares_requires_restore(filled) -> None:
    plan, exit, command_id = _reducing()
    ended = _reduction_facts(plan, command_id, filled=filled, working=False)
    assert first_reduction_protection_restore_required(exit, plan, ended)
    assert not full_exit_protection_restore_required(exit, plan, ended)
    # Without the restore the state machine still fails closed: unprotected first.
    transition = apply_exit_observation(exit, plan, ended)
    assert "UNPROTECTED_POSITION" in transition.discrepancy_codes


@pytest.mark.parametrize(
    "changes",
    [
        {"working": True},  # Still working (or done_for_day: not terminal).
        {"command_id": "someone-elses-sell"},
        {"stop": Decimal("91")},  # A stop at another price.
        {"stop": None, "protected": 0, "open_sells": 0, "available": 5},  # Residual gone.
        {"open_sells": 4, "available": 1},  # Another sell works beside the residual stop.
        {"available": 1},  # Free shares do not match the unsold quantity.
    ],
)
def test_reduction_restore_is_not_required_otherwise(changes) -> None:
    plan, exit, command_id = _reducing()
    values = {"command_id": command_id, "working": False, **changes}
    ended = _reduction_facts(plan, values.pop("command_id"), **values)
    assert not first_reduction_protection_restore_required(exit, plan, ended)


def test_fully_filled_reduction_is_never_a_restore() -> None:
    plan, exit, command_id = _reducing()
    done = _reduction_facts(plan, command_id, filled=2, working=False, available=0)
    assert not first_reduction_protection_restore_required(exit, plan, done)
    assert apply_exit_observation(exit, plan, done).exit.phase in {
        PaperExitPhase.RUNNER, PaperExitPhase.RUNNER_STOP_PENDING,
    }


def test_reduction_restore_needs_a_clean_reduction_phase() -> None:
    plan, exit, command_id = _reducing()
    ended = _reduction_facts(plan, command_id, working=False)
    for changed in (
        replace(exit, discrepancy_codes=("X",)),
        replace(exit, phase=PaperExitPhase.RUNNER),
        replace(exit, first_reduction_quantity=None),
    ):
        assert not first_reduction_protection_restore_required(changed, plan, ended)
    stale = replace(ended, broker_observed_at=ended.observed_at - timedelta(seconds=30))
    assert not first_reduction_protection_restore_required(exit, plan, stale)


# --- observation: broker facts carry the reduction sell's open quantity and time ---------


@pytest.mark.parametrize(
    "status,filled,open_quantity", [("new", 0, 2), ("partially_filled", 1, 1), ("expired", 1, 0)]
)
def test_broker_facts_report_the_reduction_sell_open_quantity(status, filled, open_quantity):
    from swing_trading_assistant.brokers import AlpacaPaperPosition, AlpacaPositionSide
    from swing_trading_assistant.paper_exit_observation import _broker_facts

    plan = _observed_plan()
    command_id = client_order_id_for(
        f"paper-exit:{plan.decision_hash}:FIRST_REDUCTION:2:2:none"
    )
    exit = replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
        pending_command_id=command_id,
        first_reduction_quantity=2,
    )
    entry = _order(
        broker_id="entry", client_id=exit.entry_client_order_id, side=PaperOrderSide.BUY,
        quantity="4", filled="4", order_type="limit", time_in_force="day", status="filled",
        limit="100",
    )
    stop = _order(
        broker_id="stop", client_id=client_order_id_for(f"protect:{exit.entry_client_order_id}:4"),
        side=PaperOrderSide.SELL, quantity="4", filled="0", order_type="stop",
        time_in_force="gtc", status="canceled", stop="94",
    )
    residual = _order(
        broker_id="residual", client_id=client_order_id_for("residual"),
        side=PaperOrderSide.SELL, quantity="2", filled="0", order_type="stop",
        time_in_force="gtc", status="new", stop="94",
    )
    sell = _order(
        broker_id="sell", client_id=command_id, side=PaperOrderSide.SELL, quantity="2",
        filled=str(filled), order_type="market", time_in_force="day", status=status,
    )
    fills = (_fill(broker_id="entry", activity_id="buy-1", side=PaperOrderSide.BUY, quantity="4"),)
    if filled:
        fills += (_fill(broker_id="sell", activity_id="sell-1", side=PaperOrderSide.SELL,
                        quantity="1", leaves="1", order_status="partially_filled"),)
    held = 4 - filled
    position = AlpacaPaperPosition(
        asset_id="asset-aapl", symbol="AAPL", quantity=Decimal(held),
        available_quantity=Decimal(held - 2 - open_quantity), side=AlpacaPositionSide.LONG,
        average_entry_price=Decimal("100"), current_price=Decimal("105"),
        market_value=Decimal(held * 105),
    )
    facts = _broker_facts(plan, exit, (entry, stop, residual, sell), fills, (position,),
                          OBSERVED)
    assert facts is not None
    assert facts.first_reduction_client_id == command_id
    assert facts.first_reduction_terminal is (status == "expired")
    assert facts.first_reduction_open_quantity == open_quantity
    assert facts.first_reduction_submitted_at == OBSERVED
    assert facts.protective_quantity == 2 and facts.confirmed_stop == Decimal("94")
    assert facts.open_sell_quantity == 2 + open_quantity
    assert facts.full_exit_open_quantity == 0


# --- observation: the closed-capable dispatch refresh (PS-108) ---------------------------


def _closed_clock(*, next_open=OBSERVED + timedelta(hours=17)):
    return {
        "is_open": False,
        "timestamp": OBSERVED.isoformat(),
        "next_open": None if next_open is None else next_open.isoformat(),
    }


def test_restore_refresh_accepts_a_closed_clock_without_reading_a_quote() -> None:
    class NoQuote(Market):
        def exit_snapshot(self, symbol):  # pragma: no cover - must not be called
            raise AssertionError("no quote is read while closed")

    plan = _observed_plan()
    broker = Broker(plan)
    broker.clock = _closed_clock
    source = _source(broker, NoQuote(), Events(), clock=lambda: OBSERVED)
    result = source.refresh_restore_facts(plan=plan, exit=new_paper_exit(plan), now=OBSERVED)
    assert result is not None
    snapshot, quote = result
    assert snapshot.regular_session_open is False and quote is None
    assert snapshot.complete and snapshot.position_quantity == 4
    # The action refresh itself stays regular-session only (PS-064 unchanged).
    assert source.refresh_action_facts(plan=plan, exit=new_paper_exit(plan), now=OBSERVED) is None


@pytest.mark.parametrize(
    "next_open",
    [None, OBSERVED - timedelta(minutes=1), OBSERVED + timedelta(days=11)],
)
def test_restore_refresh_needs_a_valid_next_open(next_open) -> None:
    plan = _observed_plan()
    broker = Broker(plan)
    broker.clock = lambda: _closed_clock(next_open=next_open)
    source = _source(broker, Market(), Events(), clock=lambda: OBSERVED)
    assert source.refresh_restore_facts(plan=plan, exit=new_paper_exit(plan), now=OBSERVED) is None


def test_restore_refresh_in_session_matches_the_action_refresh() -> None:
    plan = _observed_plan()
    broker = Broker(plan)
    broker.clock = lambda: {"is_open": True, "timestamp": OBSERVED.isoformat()}
    market = Market()
    market.exit_snapshot = lambda symbol: AlpacaExitSnapshot(
        symbol, "sip", Decimal("105"), Decimal("105.01"), None, OBSERVED, None, (), ()
    )
    source = _source(broker, market, Events(), clock=lambda: OBSERVED)
    restore = source.refresh_restore_facts(plan=plan, exit=new_paper_exit(plan), now=OBSERVED)
    action = source.refresh_action_facts(plan=plan, exit=new_paper_exit(plan), now=OBSERVED)
    assert restore is not None and restore == action
    assert restore[0].regular_session_open is True
