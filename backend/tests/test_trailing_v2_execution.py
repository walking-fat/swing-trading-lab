"""W-04 executable trailing-dead-money-v2: plan contract (N-02) and exit state machine.

Scenario IDs: PS-090..PS-096 (backend/docs/10-paper-safety-scenario-catalog.md).
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_paper_exit import NOW, _fills, _observation
from test_paper_exit import _plan as _legacy_plan
from test_planning import _candidate

from swing_trading_assistant.execution import (
    EntryIntentStatus,
    PaperExitCommandKind,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence.paper_execution import _hydrate_paper_trade_plan
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.planning.champion import exit_lifecycle_for, plan_snapshot
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

D = Decimal
SESSIONS = tuple(
    MarketSession(
        date(2025, 3, day),
        datetime(2025, 3, day, 13, 30, tzinfo=UTC),
        datetime(2025, 3, day, 20, tzinfo=UTC),
    )
    for day in (10, 11)
)


def _published(policy: str):
    parameters = replace(BASELINE_RELEASE.parameters, exit_policy=policy)
    release = replace(
        BASELINE_RELEASE, parameters=parameters, parameter_hash=parameters.parameter_hash
    )
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=_candidate(),
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(D("20000"), D("20000")),
        activation_sessions=SESSIONS,
        release=release,
    )
    assert plan is not None
    return plan


def test_v2_plan_binds_the_full_v2_contract_immutably():
    plan = _published(TRAILING_V2_POLICY)
    lifecycle = plan.exit_lifecycle
    assert lifecycle.exit_policy == TRAILING_V2_POLICY
    assert lifecycle.time_exit_holding_day == 60
    assert lifecycle.runner_trailing_atr_multiple == "4.00"
    assert lifecycle.fixed_atr14 == str(_candidate().atr14)  # ATR14 fixed at signal
    assert lifecycle.first_target_r_multiple == "NONE"
    assert lifecycle.first_reduction_fraction == "NONE"
    assert lifecycle.runner_floor == "RAISE_ONLY_AFTER_1R_COMPLETED_CLOSE"
    assert lifecycle.initial_stop == str(_candidate().initial_stop)
    snapshot = plan_snapshot(plan)
    assert snapshot["exit_lifecycle"]["exit_policy"] == TRAILING_V2_POLICY
    hydrated = _hydrate_paper_trade_plan(
        {"decision_snapshot": snapshot, "decision_hash": plan.decision_hash, "symbol": plan.symbol}
    )
    assert hydrated == plan
    # The contract is inside the decision hash: another contract is another plan.
    assert plan.decision_hash != _published("conditional-hold-v1").decision_hash


@pytest.mark.parametrize("policy", ["fixed-10-v1", "conditional-hold-v1"])
def test_legacy_plans_keep_their_exact_contract(policy):
    plan = _published(policy)
    legacy = exit_lifecycle_for(
        policy, initial_stop=_candidate().initial_stop,
        pullback_low=_candidate().pullback_low, fixed_atr14=_candidate().atr14,
    )
    assert plan.exit_lifecycle == legacy
    assert (legacy.first_target_r_multiple, legacy.first_reduction_fraction,
            legacy.runner_floor, legacy.runner_trailing_atr_multiple,
            legacy.time_exit_holding_day) == ("1.50", "0.50_FLOOR", "ACTUAL_ENTRY", "2.00", 10)


def test_design_only_v1_cannot_be_published():
    with pytest.raises(ValueError):
        _published("trailing-dead-money-v1")


# --- Exit state machine (fills 2 @ 99 + 3 @ 100: entry 99.6, R 9.6, ATR 5) ---

PRIOR_CLOSE = datetime(2026, 9, 1, 20, 0, tzinfo=UTC)  # 16:00 EDT, previous session
BELOW_ONE_R = D("105")


def _v2_plan(**changes):
    plan = _legacy_plan(**changes)
    return replace(plan, exit_lifecycle=exit_lifecycle_for(
        TRAILING_V2_POLICY, initial_stop=plan.initial_stop,
        pullback_low=plan.pullback_low, fixed_atr14=D("5.00"),
    ))


def _v2_observation(plan, *, highest=BELOW_ONE_R, through=PRIOR_CLOSE, expected=PRIOR_CLOSE,
                    close_at=PRIOR_CLOSE, **kwargs):
    return replace(
        _observation(plan=plan, highest_close=highest, **kwargs),
        highest_complete_close_at=close_at,
        complete_close_through_at=through,
        completed_closes_expected_at=expected,
    )


def _v2_frozen(plan):
    transition = apply_exit_observation(
        new_paper_exit(plan), plan, _v2_observation(plan, highest=None, close_at=None,
                                                    through=None, expected=None),
    )
    assert transition.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    assert transition.commands == ()
    return transition.exit


def test_v2_never_emits_the_first_reduction():
    """PS-090: a trade far above +1.5 R never sells half under v2."""
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), last_trade=D("130"), highest=D("105"),
    ))
    assert result.commands == () and not result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    legacy = _legacy_plan()
    legacy_result = apply_exit_observation(
        apply_exit_observation(new_paper_exit(legacy), legacy, _observation(plan=legacy)).exit,
        legacy, _observation(plan=legacy, observed_at=NOW + timedelta(seconds=1),
                             last_trade=D("130")),
    )
    assert legacy_result.commands[0].kind is PaperExitCommandKind.FIRST_REDUCTION


def test_v2_working_entry_is_never_cancelled_for_a_target():
    plan = _v2_plan()
    result = apply_exit_observation(new_paper_exit(plan), plan, _v2_observation(
        plan, entry_status=EntryIntentStatus.WORKING, entry_fills=_fills((2, "99")),
        position=2, last_trade=D("130"), highest=None, close_at=None,
    ))
    assert result.commands == () and not result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.AWAITING_ENTRY_TERMINAL


def test_v2_raise_waits_for_a_completed_close_at_or_above_one_r():
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    # +1R = 109.2: a 109.19 completed close does not activate the chandelier.
    held = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("109.19"),
    ))
    assert held.commands == () and held.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    # 109.20 activates, but 109.20 - 4 x 5 = 89.20 is below the 90 stop: no raise.
    floor = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("109.20"),
    ))
    assert floor.commands == ()


def test_v2_raise_from_completed_closes_uses_the_runner_replace_command():
    """PS-090: highest completed close 115 -> stop 95 = 115 - 4 x ATR14 (5)."""
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("115"),
    ))
    assert len(result.commands) == 1
    command = result.commands[0]
    assert command.kind is PaperExitCommandKind.RAISE_RUNNER_STOP
    assert command.stop_price == D("95.00") and command.quantity == 5
    assert command.required_protective_release_quantity == 5
    assert result.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
    assert result.exit.pending_runner_stop == D("95.00")
    # Same command identity on the same facts: a duplicate retry is idempotent.
    again = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("115"),
    ))
    assert again.commands[0].command_id == command.command_id
    # Unacknowledged: the old stop stays and nothing new is sent.
    waiting = apply_exit_observation(result.exit, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=2), highest=D("115"),
    ))
    assert waiting.commands == () and waiting.exit.phase is PaperExitPhase.RUNNER_STOP_PENDING
    # Acknowledged replacement: RUNNER on the new stop, no further raise.
    confirmed = apply_exit_observation(waiting.exit, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=3), highest=D("115"), stop=D("95.00"),
        runner_stop_id=command.command_id,
    ))
    assert confirmed.commands == ()
    assert confirmed.exit.phase is PaperExitPhase.RUNNER
    assert confirmed.exit.previous_confirmed_stop == D("95.00")


def test_v2_stop_is_never_lowered():
    """PS-090: a lower chandelier than the confirmed stop sends nothing."""
    plan = _v2_plan()
    frozen = replace(_v2_frozen(plan), previous_confirmed_stop=D("100"))
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("115"), stop=D("100"),
    ))
    assert result.commands == () and not result.discrepancy_codes
    assert result.exit.previous_confirmed_stop == D("100")


@pytest.mark.parametrize("change", [
    {"through": PRIOR_CLOSE - timedelta(days=1)},  # latest completed close not ingested
    {"through": None},
    {"expected": None},
    {"close_at": None},
    {"through": NOW - timedelta(hours=1), "expected": NOW - timedelta(hours=1),
     "close_at": NOW - timedelta(hours=1)},  # same-session close is never complete
])
def test_v2_stale_completed_close_data_neither_raises_nor_fails(change):
    """PS-096: stale or partial close evidence keeps the prior stop, no quarantine."""
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("130"), **change,
    ))
    assert result.commands == () and not result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.INITIAL_PROTECTION


def test_v2_future_close_still_quarantines():
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("130"),
        close_at=NOW + timedelta(hours=1),
    ))
    assert "COMPLETE_CLOSE_FROM_FUTURE" in result.discrepancy_codes


@pytest.mark.parametrize(("open_sells", "protected", "code"), [
    (10, 10, "OPEN_SELL_EXCEEDS_POSITION"),  # two full stops: a duplicate would oversell
    (5, 4, "UNPROTECTED_POSITION"),
])
def test_v2_raise_never_runs_over_duplicate_or_partial_stops(open_sells, protected, code):
    """PS-094: a duplicate stop (or a gap) quarantines; no raise is computed on it."""
    plan = _v2_plan()
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), highest=D("115"),
        open_sells=open_sells, protected=protected,
    ))
    assert result.commands == ()
    assert result.exit.phase is PaperExitPhase.QUARANTINED
    assert code in result.discrepancy_codes


@pytest.mark.parametrize(("day", "at", "due"), [
    (10, datetime(2026, 9, 2, 19, 45, tzinfo=UTC), False),  # no legacy day-10 exit
    (15, datetime(2026, 9, 2, 19, 45, tzinfo=UTC), False),
    (59, datetime(2026, 9, 2, 19, 45, tzinfo=UTC), False),
    (60, datetime(2026, 9, 2, 19, 44, tzinfo=UTC), False),
    (60, datetime(2026, 9, 2, 19, 45, tzinfo=UTC), True),  # 15:45 EDT
])
def test_v2_time_exit_is_day_60_at_1545(day, at, due):
    plan = _v2_plan()
    frozen = replace(_v2_frozen(plan), last_observed_at=at - timedelta(minutes=5))
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=at, holding_day=day, highest=D("105"),
    ))
    kinds = [command.kind for command in result.commands]
    assert kinds == ([PaperExitCommandKind.TIME_EXIT] if due else [])


def test_v2_day_60_early_close_cutoff():
    """PS-095: on a 13:00 ET early close the day-60 exit is due from 12:45 ET."""
    plan = _v2_plan()
    close = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)  # 13:00 EST
    frozen = replace(_v2_frozen(plan), last_observed_at=close - timedelta(hours=1))
    before = apply_exit_observation(frozen, plan, replace(_v2_observation(
        plan, observed_at=close - timedelta(minutes=16), holding_day=60,
    ), session_close_at=close))
    assert before.commands == ()
    due = apply_exit_observation(frozen, plan, replace(_v2_observation(
        plan, observed_at=close - timedelta(minutes=15), holding_day=60,
    ), session_close_at=close))
    assert [c.kind for c in due.commands] == [PaperExitCommandKind.TIME_EXIT]


def test_v2_red_regime_plan_adds_no_forced_exit():
    """The exit engine has no regime input: a RED-regime day never exits v2."""
    plan = replace(_v2_plan(), effective_regime=Regime.RED)
    frozen = _v2_frozen(plan)
    result = apply_exit_observation(frozen, plan, _v2_observation(
        plan, observed_at=NOW + timedelta(seconds=1), holding_day=30, highest=D("105"),
    ))
    assert result.commands == () and not result.discrepancy_codes


def test_v2_plan_lifecycle_mixing_contracts_is_refused():
    plan = _v2_plan()
    mixed = replace(plan, exit_lifecycle=replace(plan.exit_lifecycle,
                                                 runner_trailing_atr_multiple="2.00"))
    with pytest.raises(ValueError):
        new_paper_exit(mixed)
    legacy_numbers = replace(_legacy_plan(), exit_lifecycle=replace(
        _legacy_plan().exit_lifecycle, exit_policy=TRAILING_V2_POLICY))
    with pytest.raises(ValueError):
        new_paper_exit(legacy_numbers)
