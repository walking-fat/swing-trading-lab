"""PS-065: daily windows agree across plans, provider context and claims."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_execution_starvation import RecordingSink
from test_paper_execution import _observation, _plan, _review
from test_paper_worker_runtime import (
    CHECKPOINT_ID,
    KNOWN_OPEN_ORDERS_HASH,
    KNOWN_ORDERS_HASH,
    PORTFOLIO_COMMITMENT_HASH,
    RECENT_SEMANTIC_HASH,
    BatchQuoteSource,
    CandidateContext,
    FakeRepository,
    _account,
    _CandidateEvents,
    _gates,
    _inputs,
    _pending,
)

from swing_trading_assistant.entry_window import entry_session_window
from swing_trading_assistant.execution import (
    ApprovalStatus,
    EligibilityOutcome,
    ExecutionApproval,
    new_paper_execution,
    request_submission,
)
from swing_trading_assistant.execution_starvation import PlanExecutionEvidenceCollector
from swing_trading_assistant.paper_worker_runtime import (
    PostgresPendingPlanInputSource,
    PostgresTriggeredClaimAdapter,
    ProviderPaperCandidateContextSource,
)
from swing_trading_assistant.providers import MassiveTickerType


@pytest.mark.parametrize('day,hour,minute,expected', [
    (10, 13, 44, 'WAIT'), (10, 13, 45, 'ELIGIBLE'),
    (10, 19, 44, 'ELIGIBLE'), (10, 19, 45, 'WAIT'), (10, 19, 50, 'WAIT'),
    (11, 13, 35, 'WAIT'), (11, 13, 45, 'ELIGIBLE'),
    (11, 19, 44, 'ELIGIBLE'), (11, 19, 45, 'CANCEL_PERMANENTLY'),
])
def test_each_activation_day_has_its_own_order_window(day, hour, minute, expected):
    plan = _plan()
    now = datetime(2025, 3, day, hour, minute, tzinfo=UTC)
    execution = new_paper_execution(plan)
    review = _review(plan, execution, now=now, observation=_observation(
        observed_at=now, quote_at=now, last_trade_at=now,
    ))
    assert review.outcome.value == expected
    assert bool(request_submission(execution, plan, review).commands) == (expected == 'ELIGIBLE')


@pytest.mark.parametrize('day,hour,minute', [(10, 19, 50), (11, 13, 30)])
@pytest.mark.parametrize('last', ['95', '101'])
def test_trustworthy_pre_fill_invalidation_continues_between_daily_entry_windows(
    day, hour, minute, last,
):
    plan = _plan()
    now = datetime(2025, 3, day, hour, minute, tzinfo=UTC)
    review = _review(plan, new_paper_execution(plan), now=now, observation=_observation(
        observed_at=now, quote_at=now, last_trade_at=now, last_trade=Decimal(last),
    ))
    assert review.outcome is EligibilityOutcome.CANCEL_PERMANENTLY


@pytest.mark.parametrize('day,hour,minute,last,canceled,buckets', [
    (10, 19, 50, '99.50', False, 0),
    (11, 13, 35, '99.50', False, 0),
    (11, 13, 30, '95', True, 0),
    (10, 19, 50, '101', True, 0),
    (11, 13, 45, '98', False, 1),
])
def test_plan_producer_pending_context_authoritative_claim_and_coverage(
    day, hour, minute, last, canceled, buckets,
):
    # _plan uses build_paper_trade_plan; both pending hint and final claim use
    # their real adapters and collector. PostgreSQL is covered by the wiring test.
    plan = _plan()
    at = datetime(2025, 3, day, hour, minute, tzinfo=UTC)
    repository = FakeRepository()
    repository.pending = (_pending(plan),)
    sink = RecordingSink()
    evidence = PlanExecutionEvidenceCollector(sink)
    quotes = BatchQuoteSource({plan.symbol: Decimal(last)}, observed_at=at)
    inputs = _inputs(plan, market_session_open_at=at.replace(hour=13, minute=30),
                     market_session_close_at=at.replace(hour=20, minute=0))
    pending = PostgresPendingPlanInputSource(
        repository=repository, context=CandidateContext(inputs), quote_source=quotes,
        evidence=evidence, clock=lambda: at,
    )
    assert pending.inputs_for_cycle(now=at) is not None
    claims = PostgresTriggeredClaimAdapter(
        repository=repository, quote_source=quotes, evidence=evidence, clock=lambda: at,
    )
    assert claims.claim_next(
        now=at, submission_enabled=True, account=_account(), checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=plan, gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED), regular_session_open=True,
    ) is None
    evidence.flush()
    assert len(sink.items) == buckets
    assert ('cancel-pending' in repository.events) == canceled
    assert 'claim-triggered' not in repository.events
    assert pending.diagnostic_reason_codes() == ()


@pytest.mark.parametrize('session,opens,closes,start,end', [
    ('2026-11-27', 14, 18, (14, 45), (18, 0)),  # early close, winter time
    ('2026-09-08', 13, 20, (13, 45), (19, 45)),  # holiday-spanning plan
    ('2026-11-02', 14, 21, (14, 45), (20, 45)),  # DST changed since Friday
])
def test_calendar_intersection_preserves_early_close_and_dst(session, opens, closes, start, end):
    at = datetime.fromisoformat(session).replace(tzinfo=UTC)
    window = entry_session_window(
        valid_from=at - timedelta(days=4), expires_at=at + timedelta(days=1),
        session_date=at.date(), open_at=at.replace(hour=opens), close_at=at.replace(hour=closes),
    )
    assert window == (at.replace(hour=start[0], minute=start[1]),
                      at.replace(hour=end[0], minute=end[1]))


@pytest.mark.parametrize('at,open_expected', [
    ('2025-03-10T16:59:59+00:00', True),
    ('2025-03-10T17:00:00+00:00', False),
    ('2025-03-09T14:00:00+00:00', False),
])
def test_provider_calendar_is_authoritative_for_closed_days_and_exact_early_close(
    at, open_expected,
):
    class Calendar:
        def calendar(self, *_):
            return [
                {'date': '2025-03-10', 'open': '09:30', 'close': '13:00'},
                *({'date': f'2025-03-{day}', 'open': '09:30', 'close': '16:00'}
                  for day in (11, 12, 13, 14, 17)),
            ]

    events = _CandidateEvents(MassiveTickerType.ETF)
    context = ProviderPaperCandidateContextSource(
        calendar=Calendar(), profiles=events, earnings=events,
    ).context_for_candidate(plan=_plan(), now=datetime.fromisoformat(at))
    assert context is not None
    assert context.market_session_open is open_expected
