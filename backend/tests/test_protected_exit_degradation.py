"""PS-069: narrow, expiring protection proof never grants stale-price exit authority."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_paper_execution_workflow import _alpaca_order
from test_worker import (
    NOW,
    FakeFactory,
    _exit_facts,
    _plan,
    _preflight,
    _runtime,
    _settings,
    _stable_exit_work,
)

from swing_trading_assistant.brokers import AlpacaPaperFill, PaperOrderSide, client_order_id_for
from swing_trading_assistant.execution import (
    PaperExitPhase,
    PaperExitTransition,
    new_paper_execution,
)
from swing_trading_assistant.worker import (
    PaperExitDegradedFacts,
    PaperExitRecoveryBatch,
    _degraded_exit_assessment,
    run_worker_cycle,
)


def _degraded(work, *, at=NOW):
    fresh = _exit_facts(work, observed_at=at)
    entry = _alpaca_order(new_paper_execution(work.plan), status="filled",
                          filled=str(work.plan.quantity))
    stop = replace(entry, broker_order_id="22222222-2222-4222-8222-222222222222",
                   client_order_id=client_order_id_for(
                       f"protect:{entry.client_order_id}:{work.plan.quantity}"),
                   side=PaperOrderSide.SELL, order_type="stop", time_in_force="gtc",
                   status="new", filled_quantity=Decimal(0), limit_price=None,
                   stop_price=work.plan.initial_stop)
    f = work.exit.frozen_entry_fills[0]
    fill = AlpacaPaperFill(
        activity_id=f.fill_id, broker_order_id=entry.broker_order_id, symbol=work.plan.symbol,
        side=PaperOrderSide.BUY, quantity=Decimal(f.quantity), price=f.price,
        cumulative_quantity=Decimal(f.quantity), leaves_quantity=Decimal(0),
        transaction_at=f.filled_at, order_status="filled",
    )
    snapshot = replace(fresh.broker_snapshot, entry_order=entry, protective_orders=(stop,),
                       recent_orders=(entry, stop), recent_fills=(fill,))
    return PaperExitDegradedFacts(
        observation=replace(fresh.observation, market_snapshot_current=False,
                            last_trade_at=at - timedelta(seconds=10)),
        broker_snapshot=snapshot,
        quote_at=at, bid=work.plan.maximum_entry - Decimal('.05'),
        ask=work.plan.maximum_entry + Decimal('.05'), facts_started_at=at,
        events_valid_until=at + timedelta(minutes=1),
        session_close_at=at + timedelta(hours=1),
    )


@pytest.mark.parametrize("full_age", [30, 61, None])
def test_v1_broker_observation_cannot_renew_full_trade_grace(full_age):
    work = _stable_exit_work(_plan())
    current = replace(work.exit, observation_evidence_version=1,
                      last_observed_at=NOW - timedelta(seconds=1),
                      last_full_trade_observed_at=(None if full_age is None else
                                                  NOW - timedelta(seconds=full_age)))
    work = replace(work, previous_exit=current, transition=PaperExitTransition(current))
    deadline, _ = _degraded_exit_assessment(work, _degraded(work), NOW)
    assert (deadline is not None) is (full_age == 30)


@pytest.mark.parametrize('failure', [
    None, 'stop', 'quantity', 'emergency', 'event', 'day11', 'entry_working',
    'triggered', 'phase', 'pending', 'discrepancy', 'wrong_fills', 'quote_stale',
    'quote_future', 'trade_future', 'trade_61', 'last_full_61', 'full_future',
    'at_stop', 'at_target', 'old_trade_target', 'wide_spread', 'events_expired',
    'closed', 'assembly_slow', 'journal_failure', 'claim_delay', 'candidate_rejected',
    'bad_target', 'reduction_remnant', 'runner_remnant', 'market_claim', 'wrong_symbol',
    'no_entry_order', 'no_stop_order', 'no_fill_record', 'bad_cumulative', 'bad_leaves',
    'entry_pending', 'stop_pending', 'entry_wrong_limit', 'prior_phase',
])
def test_ps_069_only_bounded_protected_stale_trade_can_reach_claim(failure):
    work = _stable_exit_work(_plan())
    facts = _degraded(work)
    o = facts.observation
    if failure in {'no_entry_order', 'no_stop_order', 'no_fill_record', 'bad_cumulative',
                   'bad_leaves', 'entry_pending', 'stop_pending', 'entry_wrong_limit'}:
        snap = facts.broker_snapshot
        if failure == 'no_entry_order':
            snap = replace(snap, entry_order=None)
        elif failure == 'no_stop_order':
            snap = replace(snap, protective_orders=())
        elif failure == 'no_fill_record':
            snap = replace(snap, recent_fills=())
        elif failure in {'bad_cumulative', 'bad_leaves'}:
            fill = replace(snap.recent_fills[0], **{
                'cumulative_quantity' if failure == 'bad_cumulative' else 'leaves_quantity':
                    Decimal(99),
            })
            snap = replace(snap, recent_fills=(fill,))
        elif failure in {'entry_pending', 'entry_wrong_limit'}:
            entry = replace(snap.entry_order, **({'status': 'pending_cancel'}
                if failure == 'entry_pending' else {'limit_price': Decimal('999')}))
            snap = replace(snap, entry_order=entry, recent_orders=(entry, *snap.protective_orders))
        else:
            stop = replace(snap.protective_orders[0], status='pending_cancel')
            snap = replace(snap, protective_orders=(stop,), recent_orders=(snap.entry_order, stop))
        facts = replace(facts, broker_snapshot=snap)
    elif failure == 'prior_phase':
        work = replace(work, previous_exit=replace(work.previous_exit,
                                                  phase=PaperExitPhase.RUNNER_STOP_PENDING))
    elif failure == 'stop':
        o = replace(o, confirmed_stop=work.plan.initial_stop - 1)
    elif failure == 'quantity':
        o = replace(o, confirmed_protective_quantity=1)
    elif failure in {'emergency', 'event', 'triggered'}:
        field = {'emergency': 'emergency_exit_required', 'event': 'mandatory_event_exit_due',
                 'triggered': 'protective_triggered_or_filled'}[failure]
        o = replace(o, **{field: True})
    elif failure == 'day11':
        o = replace(o, holding_day=11)
    elif failure == 'entry_working':
        from swing_trading_assistant.execution import EntryIntentStatus
        o = replace(o, entry_intent_status=EntryIntentStatus.WORKING)
    elif failure in {'phase', 'pending', 'discrepancy', 'last_full_61', 'full_future',
                     'bad_target', 'reduction_remnant', 'runner_remnant'}:
        fields = {
            'phase': {'phase': PaperExitPhase.RUNNER},
            'pending': {'pending_command_id': 'pending'},
            'discrepancy': {'discrepancy_codes': ('BAD',)},
            'last_full_61': {'last_observed_at': NOW - timedelta(seconds=61)},
            'full_future': {'last_observed_at': NOW + timedelta(seconds=1)},
            'bad_target': {'first_target': work.exit.first_target + 1},
            'reduction_remnant': {'first_reduction_filled_quantity': 1},
            'runner_remnant': {'pending_runner_stop': Decimal('98')},
        }[failure]
        changed = replace(work.exit, **fields)
        work = replace(work, transition=PaperExitTransition(changed))
    elif failure == 'wrong_fills':
        o = replace(o, entry_fills=())
    elif failure in {'quote_stale', 'quote_future'}:
        facts = replace(facts, quote_at=NOW + timedelta(
            seconds=1 if failure == 'quote_future' else -6))
    elif failure in {'trade_future', 'trade_61'}:
        o = replace(o, last_trade_at=NOW + timedelta(
            seconds=1 if failure == 'trade_future' else -61))
    elif failure == 'at_stop':
        facts = replace(facts, bid=work.plan.initial_stop)
    elif failure == 'at_target':
        facts = replace(facts, ask=work.exit.first_target)
    elif failure == 'old_trade_target':
        o = replace(o, last_trade=work.exit.first_target)
    elif failure == 'wide_spread':
        facts = replace(facts, bid=facts.bid - 1)
    elif failure == 'events_expired':
        facts = replace(facts, events_valid_until=NOW)
    elif failure == 'closed':
        facts = replace(facts, session_close_at=NOW)
    elif failure == 'assembly_slow':
        facts = replace(facts, facts_started_at=NOW - timedelta(seconds=6))
    elif failure == 'market_claim':
        o = replace(o, market_snapshot_current=True)
    elif failure == 'wrong_symbol':
        o = replace(o, symbol='BAD')
        facts = replace(facts, observation=o,
                        broker_snapshot=replace(facts.broker_snapshot, symbol='BAD'))
    facts = replace(facts, observation=o)
    events = []
    candidate = replace(work.plan, decision_hash='d' * 64, setup_key='other-candidate')
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
        preflight=_preflight(candidate_plan=candidate,
                             data_eligible=failure != 'candidate_rejected'),
    )
    if failure == 'journal_failure':
        runtime.exit_application_workflow.observation_codes = ('ORDER_OWNERSHIP_MISMATCH',)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        now=NOW, clock=lambda: NOW + timedelta(seconds=5 if failure == 'claim_delay' else 0),
    )
    assert 'exit-apply' not in events and 'exit-recover' not in events
    assert not report.submission_attempted
    assert ('claim' in events) is (failure is None)
    if failure is None:
        assert report.degraded_exit_symbols == (work.plan.symbol,)
        assert report.exit_application_statuses == ('DEGRADED',)
        assert 'PROTECTED_EXIT_TRADE_STALE' in report.reason_codes
    else:
        assert report.status == 'BLOCKED'


def test_ps_069_repeated_reads_and_restart_cannot_extend_full_observation_budget():
    work = _stable_exit_work(_plan())
    original = work.exit.last_observed_at
    for seconds in (0, 30, 58, 60, 90):
        at = NOW + timedelta(seconds=seconds)
        # Fresh quote and newer (but still stale) last trade cannot reset the
        # independently bounded durable last FULL exit observation.
        restored = replace(work, transition=PaperExitTransition(replace(work.exit)))
        deadline, codes = _degraded_exit_assessment(restored, _degraded(restored, at=at), at)
        assert (deadline is not None) is (seconds < 59)
        assert bool(codes) is (seconds >= 59)
        assert restored.exit.last_observed_at == original


@pytest.mark.parametrize('limiter', ['quote', 'trade', 'full', 'events', 'close'])
def test_ps_069_deadline_preserves_earliest_original_evidence_boundary(limiter):
    work = _stable_exit_work(_plan())
    facts = _degraded(work)
    if limiter == 'quote':
        facts = replace(facts, quote_at=NOW - timedelta(seconds=4))
    elif limiter == 'trade':
        facts = replace(facts, observation=replace(
            facts.observation, last_trade_at=NOW - timedelta(seconds=59)))
    elif limiter == 'full':
        changed = replace(work.exit, last_observed_at=NOW - timedelta(seconds=59))
        work = replace(work, previous_exit=changed, transition=PaperExitTransition(changed))
    elif limiter == 'events':
        facts = replace(facts, events_valid_until=NOW + timedelta(seconds=1))
    else:
        facts = replace(facts, session_close_at=NOW + timedelta(seconds=1))
    deadline, codes = _degraded_exit_assessment(work, facts, NOW)
    assert not codes
    assert deadline == NOW + timedelta(seconds=1)


@pytest.mark.parametrize('claim_delay', [0, 5])
def test_ps_069_worker_to_real_entry_workflow_carries_protection_expiry(monkeypatch, claim_delay):
    from test_paper_execution_workflow import FakeQuoteSource, _workflow

    from swing_trading_assistant.worker import PaperExecutionWork
    from swing_trading_assistant.workflows.paper_execution import activation_observation_from_alpaca

    work = _stable_exit_work(_plan())
    candidate = replace(work.plan, symbol='MSFT', decision_hash='d' * 64, setup_key='new-msft')
    events = []
    workflow, _, broker = _workflow(events, symbol='MSFT')
    current = [NOW]
    workflow._clock = lambda: current[0]
    execution = new_paper_execution(candidate)
    broker.entry_order = replace(_alpaca_order(execution), symbol='MSFT')
    activation = activation_observation_from_alpaca(
        FakeQuoteSource(events, symbol='MSFT').activation_snapshot('MSFT'),
        observed_at=NOW, regular_session_open=True,
    )
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=_degraded(work),
        preflight=_preflight(candidate_plan=candidate),
        claimed=PaperExecutionWork(candidate, execution, activation_observation=activation),
    )
    original = runtime.claims.claim_next

    def delayed_claim(**kwargs):
        value = original(**kwargs)
        current[0] += timedelta(seconds=claim_delay)
        return value

    monkeypatch.setattr(runtime.claims, 'claim_next', delayed_claim)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, execution_workflow=workflow)),
        now=NOW, clock=lambda: current[0],
    )
    assert report.claimed_new_intent
    assert report.submission_attempted is (claim_delay == 0)
    assert len(broker.submissions) == (1 if claim_delay == 0 else 0)
    assert report.degraded_exit_symbols == (work.plan.symbol,)
    assert 'exit-apply' not in events


def test_ps_069_time_exit_boundary_caps_exception_before_day_ten_exit():
    from datetime import UTC, datetime

    at = datetime(2025, 3, 10, 19, 44, 59, tzinfo=UTC)
    work = _stable_exit_work(_plan())
    changed = replace(work.exit, last_observed_at=at - timedelta(seconds=1))
    work = replace(work, previous_exit=changed, transition=PaperExitTransition(changed))
    facts = _degraded(work, at=at)
    facts = replace(facts, observation=replace(facts.observation, holding_day=10))
    deadline, codes = _degraded_exit_assessment(work, facts, at)
    assert not codes and deadline == at + timedelta(seconds=1)
    after = _degraded(work, at=at + timedelta(seconds=1))
    after = replace(after, observation=replace(after.observation, holding_day=10))
    assert _degraded_exit_assessment(work, after, at + timedelta(seconds=1))[1]
