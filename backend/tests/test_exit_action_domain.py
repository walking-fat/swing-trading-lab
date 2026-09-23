from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_exit import NOW, _frozen_exit, _observation, _plan

from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import (
    PaperExitPhase,
    PriorProtection,
    apply_exit_observation,
)


def evidence_observation(action, age, **kwargs):
    plan = _plan()
    obs = _observation(plan=plan, observed_at=NOW + timedelta(seconds=2), **kwargs)
    obs = replace(
        obs,
        last_trade=None if age is None else obs.last_trade,
        last_trade_at=None if age is None else obs.observed_at - timedelta(seconds=age),
    )
    evidence = ExitActionEvidence(
        action=action,
        plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol,
        evaluated_at=obs.observed_at,
        broker_observed_at=obs.broker_observed_at,
        quote_at=obs.observed_at,
        bid=Decimal("120"),
        ask=Decimal("121"),
        trade_at=obs.last_trade_at,
        last_trade=obs.last_trade,
        events_valid_until=NOW + timedelta(hours=1),
        session_close_at=NOW + timedelta(hours=2),
        complete_close=obs.highest_complete_close,
        complete_close_at=obs.highest_complete_close_at,
        complete_history_verified=True,
    )
    return replace(obs, action_evidence=evidence)


@pytest.mark.parametrize("age", [8, 24, 120, None])
@pytest.mark.parametrize("obligation", ["event", "time", "emergency"])
def test_mandatory_exit_independent_of_trade(age, obligation):
    plan = _plan()
    previous = _frozen_exit(plan)
    obs = evidence_observation(
        ExitEvidenceAction.MANDATORY_EXIT,
        age,
        event_exit=obligation == "event",
        holding_day=11 if obligation == "time" else 1,
        emergency=obligation == "emergency",
    )
    result = apply_exit_observation(previous, plan, obs)
    assert len(result.commands) == 1
    assert result.exit.last_full_trade_observed_at == previous.last_observed_at


@pytest.mark.parametrize("age", [8, 24, 120, None])
def test_target_still_requires_fresh_trade(age):
    plan = _plan()
    previous = _frozen_exit(plan)
    obs = evidence_observation(ExitEvidenceAction.TRADE_TARGET, age, last_trade=Decimal("120"))
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit == previous
    assert result.commands == ()
    assert "ACTION_TRADE_EVIDENCE_STALE" in result.discrepancy_codes


@pytest.mark.parametrize("age,allowed", [(5, True), (5.001, False)])
def test_target_boundary(age, allowed):
    plan = _plan()
    obs = evidence_observation(ExitEvidenceAction.TRADE_TARGET, age, last_trade=Decimal("120"))
    assert bool(apply_exit_observation(_frozen_exit(plan), plan, obs).commands) is allowed


@pytest.mark.parametrize("age", [8, 24, 120, None])
def test_runner_formula_no_trade_or_grace_refresh(age):
    plan = _plan()
    previous = replace(_frozen_exit(plan), phase=PaperExitPhase.RUNNER)
    obs = evidence_observation(ExitEvidenceAction.RUNNER_STOP, age, highest_close=Decimal("115"))
    result = apply_exit_observation(previous, plan, obs)
    assert result.commands[0].stop_price == Decimal("105")
    assert result.exit.last_full_trade_observed_at == previous.last_observed_at


def test_runner_bid_boundary_blocks_without_quarantine():
    plan = _plan()
    previous = replace(_frozen_exit(plan), phase=PaperExitPhase.RUNNER)
    obs = evidence_observation(ExitEvidenceAction.RUNNER_STOP, None, highest_close=Decimal("130"))
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit == previous
    assert not result.commands
    assert "RUNNER_STOP_NOT_BELOW_EXECUTABLE_BID" in result.discrepancy_codes


def test_runner_new_price_cannot_reset_plan_action_kind_recovery_limit():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.RUNNER,
        restored_actions=(
            ("RAISE_RUNNER_STOP", "different-root", "old-restore", "old-command"),
            ("RAISE_RUNNER_STOP", "different-root", "old-restore2", "old-retry"),
        ),
    )
    obs = evidence_observation(ExitEvidenceAction.RUNNER_STOP, None, highest_close=Decimal("115"))
    unrestricted = apply_exit_observation(replace(previous, restored_actions=()), plan, obs)
    assert unrestricted.commands[0].stop_price == Decimal("105")
    blocked = apply_exit_observation(previous, plan, obs)
    assert not blocked.commands
    assert blocked.discrepancy_codes == ("ACTION_RETRY_EXHAUSTED",)


def test_broker_confirmation_does_not_fall_through_to_runner():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
        first_reduction_quantity=2,
        pending_command_id="reduction",
    )
    obs = evidence_observation(
        ExitEvidenceAction.BROKER_RECONCILIATION,
        None,
        position=3,
        reduction_filled=2,
        reduction_id="reduction",
        highest_close=Decimal("115"),
    )
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit.phase is PaperExitPhase.RUNNER
    assert not result.commands
    assert result.exit.last_full_trade_observed_at == previous.last_observed_at


def test_missing_quote_for_due_exit_explicitly_blocked():
    plan = _plan()
    previous = _frozen_exit(plan)
    obs = evidence_observation(ExitEvidenceAction.MANDATORY_EXIT, None, event_exit=True)
    obs = replace(obs, action_evidence=replace(obs.action_evidence, quote_at=None))
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit == previous
    assert result.discrepancy_codes[0] == "EXIT_REQUIRED_BLOCKED"


@pytest.mark.parametrize("field", ["quote_at", "broker_observed_at"])
@pytest.mark.parametrize("age", [-1, 5.001])
def test_original_source_clocks_reject_future_and_stale(field, age):
    plan = _plan()
    previous = _frozen_exit(plan)
    obs = evidence_observation(ExitEvidenceAction.MANDATORY_EXIT, None, event_exit=True)
    stamp = obs.observed_at - timedelta(seconds=age)
    obs = replace(obs, action_evidence=replace(obs.action_evidence, **{field: stamp}))
    if field == "broker_observed_at":
        obs = replace(obs, broker_observed_at=stamp)
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit == previous
    assert not result.commands
    assert result.discrepancy_codes[0] == "EXIT_REQUIRED_BLOCKED"


def test_broker_only_fresh_trade_does_not_renew_trade_clock():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        observation_evidence_version=1,
        last_full_trade_observed_at=NOW - timedelta(seconds=30),
    )
    obs = evidence_observation(ExitEvidenceAction.BROKER_RECONCILIATION, 1)
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit.last_observed_at == obs.observed_at
    assert result.exit.last_full_trade_observed_at == previous.last_full_trade_observed_at


def test_restore_confirmation_does_not_fall_through_to_due_exit():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
        pending_runner_stop=Decimal("90"),
        pending_command_id="restore",
        restore_context=PriorProtection(
            "original", Decimal("90"), 5, "stop", "broker", "EVENT_EXIT", "original"
        ),
    )
    obs = evidence_observation(
        ExitEvidenceAction.BROKER_RECONCILIATION, None, runner_stop_id="restore", event_exit=True
    )
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit.phase is PaperExitPhase.INITIAL_PROTECTION


def test_restored_failed_reduction_does_not_become_runner_and_retries_once():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
        pending_runner_stop=Decimal("90"),
        pending_command_id="restore",
        first_reduction_quantity=2,
        first_reduction_filled_quantity=0,
        restore_context=PriorProtection(
            "original", Decimal("90"), 5, "stop", "broker", "FIRST_REDUCTION", "original"
        ),
    )
    confirmed = apply_exit_observation(
        previous,
        plan,
        evidence_observation(
            ExitEvidenceAction.BROKER_RECONCILIATION,
            None,
            runner_stop_id="restore",
        ),
    )
    assert confirmed.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    assert confirmed.exit.first_reduction_quantity is None
    assert confirmed.exit.restored_actions == (
        ("FIRST_REDUCTION", "original", "restore", "original"),
    )
    obs = evidence_observation(ExitEvidenceAction.TRADE_TARGET, 0, last_trade=Decimal("120"))
    obs = replace(
        obs,
        observed_at=obs.observed_at + timedelta(seconds=1),
        broker_observed_at=obs.broker_observed_at + timedelta(seconds=1),
    )
    obs = replace(
        obs,
        action_evidence=replace(
            obs.action_evidence,
            evaluated_at=obs.observed_at,
            broker_observed_at=obs.broker_observed_at,
        ),
    )
    retry = apply_exit_observation(confirmed.exit, plan, obs)
    assert retry.commands[0].idempotency_key.endswith(":retry1")
    exhausted = replace(
        confirmed.exit,
        restored_actions=(
            *confirmed.exit.restored_actions,
            ("FIRST_REDUCTION", "original", "restore2", "retry1"),
        ),
    )
    result = apply_exit_observation(exhausted, plan, obs)
    assert not result.commands
    assert "ACTION_RETRY_EXHAUSTED" in result.discrepancy_codes
    assert not result.commands
    assert result.exit.last_full_trade_observed_at == previous.last_observed_at


def test_missing_events_not_bypassed_by_fresh_quote():
    plan = _plan()
    obs = evidence_observation(ExitEvidenceAction.MANDATORY_EXIT, None, event_exit=True)
    result = apply_exit_observation(
        _frozen_exit(plan), plan, replace(obs, event_snapshot_current=False)
    )
    assert not result.commands
    assert "EVENT_SNAPSHOT_STALE" in result.discrepancy_codes


def test_mandatory_partial_restoration_keeps_obligation_visible():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
        pending_runner_stop=Decimal("90"),
        pending_command_id="restore",
        last_broker_position_quantity=4,
        restore_context=PriorProtection(
            "failed-exit", Decimal("90"), 5, "old-stop", "broker-stop", "TIME_EXIT", "failed-exit"
        ),
    )
    obs = evidence_observation(
        ExitEvidenceAction.BROKER_RECONCILIATION, None, runner_stop_id="restore"
    )
    obs = replace(
        obs,
        broker_position_quantity=4,
        aggregate_open_sell_quantity=4,
        confirmed_protective_quantity=4,
    )
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    assert result.exit.restore_context == previous.restore_context
    assert result.discrepancy_codes == ("MANDATORY_PARTIAL_REVIEW_REQUIRED",)
    assert not result.commands


def test_partial_reduction_review_blocks_target_but_not_mandatory_exit():
    plan = _plan()
    previous = replace(
        _frozen_exit(plan),
        first_reduction_quantity=2,
        first_reduction_filled_quantity=1,
    )
    target = evidence_observation(ExitEvidenceAction.TRADE_TARGET, 0)
    blocked = apply_exit_observation(previous, plan, target)
    assert not blocked.commands
    assert "PARTIAL_REDUCTION_REVIEW_REQUIRED" in blocked.discrepancy_codes
    mandatory = evidence_observation(ExitEvidenceAction.MANDATORY_EXIT, None, event_exit=True)
    mandatory = replace(
        mandatory,
        broker_position_quantity=previous.frozen_entry_quantity - 1,
        aggregate_open_sell_quantity=previous.frozen_entry_quantity - 1,
        confirmed_protective_quantity=previous.frozen_entry_quantity - 1,
    )
    result = apply_exit_observation(previous, plan, mandatory)
    assert len(result.commands) == 1, result.discrepancy_codes


def test_runner_incomplete_history_cannot_authorize_action():
    plan = _plan()
    previous = replace(_frozen_exit(plan), phase=PaperExitPhase.RUNNER)
    obs = evidence_observation(ExitEvidenceAction.RUNNER_STOP, None)
    obs = replace(
        obs,
        action_evidence=replace(
            obs.action_evidence,
            complete_history_verified=False,
        ),
    )
    result = apply_exit_observation(previous, plan, obs)
    assert result.exit == previous
    assert not result.commands
    assert "ACTION_COMPLETE_BAR_INVALID" in result.discrepancy_codes
