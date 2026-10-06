"""Conditional evaluation evidence survives restart without rewriting old plans."""
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_exit import NOW, _frozen_exit, _observation, _plan

from swing_trading_assistant.execution import apply_exit_observation
from swing_trading_assistant.persistence.paper_execution import PersistenceConflict, canonical_hash
from swing_trading_assistant.persistence.paper_exit import (
    _exit_snapshot,
    _hydrate_exit,
    _json_safe,
    _validate_exit_transition,
)


def conditional_plan():
    plan = _plan()
    return replace(plan, exit_lifecycle=replace(plan.exit_lifecycle,
                                               exit_policy='conditional-hold-v1'))


def observation(plan, **changes):
    current = NOW.replace(hour=19, minute=45)
    close_at = current.replace(hour=20, minute=0) - timedelta(days=1)
    return replace(_observation(plan=plan, observed_at=current, holding_day=10),
                   completed_closes=tuple(Decimal(v) for v in (101, 102, 103, 104, 105, 106)),
                   completed_closes_at=close_at, completed_closes_expected_at=close_at,
                   session_close_at=current.replace(hour=20, minute=0), **changes)


def test_restart_reconstructs_audit_and_identical_next_decision():
    plan = conditional_plan()
    initial = _frozen_exit(plan)
    observed = observation(plan)
    accepted = apply_exit_observation(initial, plan, observed)
    audit = accepted.exit.hold_evaluation
    assert audit is not None and not audit.time_exit_due
    assert initial.hold_evaluation is None
    _validate_exit_transition(plan, initial, accepted)
    raw = _json_safe(_exit_snapshot(accepted.exit))
    restored = _hydrate_exit(raw, canonical_hash(raw), plan)
    assert restored == accepted.exit
    subsequent = replace(observed, observed_at=observed.observed_at + timedelta(seconds=1),
                         broker_observed_at=observed.observed_at,
                         last_trade_at=observed.observed_at)
    assert apply_exit_observation(restored, plan, subsequent) == apply_exit_observation(
        accepted.exit, plan, subsequent)


@pytest.mark.parametrize('change', ['market_stale', 'broker_stale', 'close_stale', 'before_cutoff',
                                  'event', 'emergency', 'protective'])
def test_unaccepted_or_preempted_observations_do_not_stamp(change):
    plan = conditional_plan()
    original = _frozen_exit(plan)
    observed = observation(plan)
    if change == 'market_stale':
        observed = replace(observed, market_snapshot_current=False)
    elif change == 'broker_stale':
        observed = replace(observed, broker_observed_at=NOW - timedelta(days=1))
    elif change == 'close_stale':
        observed = replace(observed, completed_closes_at=NOW - timedelta(days=2))
    elif change == 'before_cutoff':
        earlier = observed.observed_at - timedelta(minutes=1)
        observed = replace(observed, observed_at=earlier, broker_observed_at=earlier,
                           last_trade_at=earlier)
    elif change == 'event':
        observed = replace(observed, mandatory_event_exit_due=True)
    elif change == 'emergency':
        observed = replace(observed, emergency_exit_required=True)
    else:
        observed = replace(observed, protective_triggered_or_filled=True)
    result = apply_exit_observation(original, plan, observed)
    assert result.exit.hold_evaluation is None
    assert original.hold_evaluation is None


def test_failed_condition_is_a_reproducible_exit_evaluation():
    plan = conditional_plan()
    observed = observation(plan)
    observed = replace(observed, completed_closes=tuple(Decimal(100) for _ in range(6)))
    result = apply_exit_observation(_frozen_exit(plan), plan, observed)
    assert result.exit.hold_evaluation is not None
    assert result.exit.hold_evaluation.time_exit_due
    assert result.commands[0].kind.value == 'TIME_EXIT'
    raw = _json_safe(_exit_snapshot(result.exit))
    assert _hydrate_exit(raw, canonical_hash(raw), plan) == result.exit


def test_legacy_snapshot_omits_audit_and_keeps_original_hash():
    plan = _plan()
    original = _frozen_exit(plan)
    legacy = asdict(original)
    for field in ('hold_evaluation', 'restore_context', 'restored_actions',
                  'observation_evidence_version', 'last_full_trade_observed_at',
                  'refused_stop_replaces', 'refused_stop_targets'):
        legacy.pop(field)
    assert canonical_hash(_exit_snapshot(original)) == canonical_hash(legacy)
    result = apply_exit_observation(original, plan, observation(plan))
    assert result.exit.hold_evaluation is None
    raw = _json_safe(_exit_snapshot(original))
    assert _hydrate_exit(raw, canonical_hash(raw), plan) == original


@pytest.mark.parametrize('field,value', [('time_exit_due', True), ('holding_day', True),
                                        ('policy', 'fixed-10-v1'), ('actual_entry', '999'),
                                        ('actual_entry', 'not-a-number')])
def test_rehashed_but_inconsistent_audit_is_rejected(field, value):
    plan = conditional_plan()
    result = apply_exit_observation(_frozen_exit(plan), plan, observation(plan))
    raw = _json_safe(_exit_snapshot(result.exit))
    raw['hold_evaluation'][field] = value
    with pytest.raises(PersistenceConflict):
        _hydrate_exit(raw, canonical_hash(raw), plan)


def test_early_close_boundary_is_audited():
    plan = conditional_plan()
    observed = observation(plan)
    early = observed.observed_at.replace(hour=16, minute=45) + timedelta(days=1)
    prior = NOW.replace(hour=20, minute=0)
    observed = replace(observed, observed_at=early, broker_observed_at=early,
                       last_trade_at=early, session_close_at=early + timedelta(minutes=15),
                       completed_closes_at=prior, completed_closes_expected_at=prior)
    result = apply_exit_observation(_frozen_exit(plan), plan, observed)
    assert result.exit.hold_evaluation is not None
    assert result.exit.hold_evaluation.session_close_at == observed.session_close_at


@pytest.mark.parametrize('stale_quote', [False, True])
def test_action_specific_evidence_validated_before_audit_stamp(stale_quote):
    from swing_trading_assistant.execution.exit_evidence import (
        ExitActionEvidence,
        ExitEvidenceAction,
    )
    plan = conditional_plan()
    observed = observation(plan)
    evidence = ExitActionEvidence(
        action=ExitEvidenceAction.TRADE_TARGET, plan_decision_hash=plan.decision_hash,
        symbol=plan.symbol, evaluated_at=observed.observed_at,
        broker_observed_at=observed.broker_observed_at,
        quote_at=observed.observed_at - timedelta(seconds=60 if stale_quote else 1),
        bid=Decimal(99), ask=Decimal(100), trade_at=observed.last_trade_at,
        last_trade=observed.last_trade, events_valid_until=observed.session_close_at,
        session_close_at=observed.session_close_at,
        complete_close=observed.highest_complete_close,
        complete_close_at=observed.highest_complete_close_at,
    )
    result = apply_exit_observation(_frozen_exit(plan), plan,
                                    replace(observed, action_evidence=evidence))
    if stale_quote:
        assert result.exit.hold_evaluation is None
        assert 'ACTION_QUOTE_EVIDENCE_INVALID' in result.discrepancy_codes
    else:
        assert result.exit.hold_evaluation is not None
        raw = _json_safe(_exit_snapshot(result.exit))
        assert _hydrate_exit(raw, canonical_hash(raw), plan) == result.exit


def test_audit_cannot_disappear_from_followup_transition():
    plan = conditional_plan()
    accepted = apply_exit_observation(_frozen_exit(plan), plan, observation(plan))
    erased = replace(accepted, exit=replace(accepted.exit, hold_evaluation=None))
    with pytest.raises(PersistenceConflict, match="cannot disappear"):
        _validate_exit_transition(plan, accepted.exit, erased)
