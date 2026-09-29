from __future__ import annotations

import io
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config

from swing_trading_assistant.execution.paper import ActivationObservation, PaperExecutionGates
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, Regime
from swing_trading_assistant.strategy.shadow_challenger import (
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleObservation,
    ShadowEquityPoint,
    ShadowLifecycle,
    ShadowOutcome,
    ShadowPlan,
    ShadowPlanState,
    ShadowPromotionContext,
    apply_shadow_observation,
    assess_shadow_promotion,
    shadow_interval_evidence_hash,
    shadow_plan_id,
    shadow_program_id,
)

NOW = datetime(2026, 9, 9, 14, tzinfo=UTC)
BASE_HASH = "a" * 64
CHALLENGER_PARAMETERS = replace(DEFAULT_PARAMETERS, close_location_minimum=Decimal("0.55"))
CHALLENGER_HASH = CHALLENGER_PARAMETERS.parameter_hash
RISK_HASH = "c" * 64


def _program() -> FrozenShadowProgram:
    hypothesis_id = uuid.UUID("10000000-0000-0000-0000-000000000001")
    trial_id = uuid.UUID("20000000-0000-0000-0000-000000000002")
    return FrozenShadowProgram(
        id=shadow_program_id(hypothesis_id=hypothesis_id, source_trial_id=trial_id),
        hypothesis_id=hypothesis_id,
        source_trial_id=trial_id,
        strategy_id="champion_trend_pullback",
        base_strategy_version="1.3.0",
        base_parameter_hash=BASE_HASH,
        challenger_parameter_hash=CHALLENGER_HASH,
        challenger_parameters=CHALLENGER_PARAMETERS.as_json_value(),
        risk_envelope_hash=RISK_HASH,
        universe_release_hash="1" * 64,
        market_calendar_hash="2" * 64,
        planning_policy_hash="3" * 64,
        historical_evidence_hash="d" * 64,
        initial_checkpoint_hash="f" * 64,
        initial_equity=Decimal("100000"),
        initial_cash=Decimal("100000"),
        initial_buying_power=Decimal("100000"),
        holdout_started_on=date(2026, 9, 8),
        holdout_planning_ends_on=date(2026, 9, 28),
        frozen_at=datetime(2026, 9, 7, 20, tzinfo=UTC),
    )


def _paper_plan() -> PaperTradePlan:
    lifecycle = ExitLifecycle(
        initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
        initial_stop="95",
        pullback_low="94",
        first_target_r_multiple="1.50",
        first_reduction_fraction="0.50_FLOOR",
        runner_floor="ACTUAL_ENTRY",
        runner_trailing_atr_multiple="2.00",
        fixed_atr14="2",
        time_exit_holding_day=10,
        after_hours_disabled=True,
    )
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="shadow-challenger",
        portfolio="CHAMPION_PAPER",
        symbol="XYZ",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("100000"),
        settled_unreserved_cash=Decimal("100000"),
        risk_budget=Decimal("250"),
        notional_cap=Decimal("10000"),
        sizing_risk_per_share=Decimal("7.10"),
        quantity=10,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("100"),
        maximum_entry=Decimal("102"),
        initial_stop=Decimal("95"),
        pullback_low=Decimal("94"),
        planned_risk=Decimal("70"),
        maximum_notional=Decimal("1020"),
        valid_from=NOW - timedelta(minutes=15),
        expires_at=NOW + timedelta(days=1),
        exit_lifecycle=lifecycle,
        setup_key="champion_trend_pullback:shadow:XYZ:2026-09-05:2026-09-08",
        decision_hash="e" * 64,
    )


def _shadow_plan() -> ShadowPlan:
    program = _program()
    paper_plan = _paper_plan()
    return ShadowPlan(
        id=shadow_plan_id(
            program_id=program.id,
            cohort=ShadowCohort.CHALLENGER,
            decision_hash=paper_plan.decision_hash,
        ),
        program=program,
        cohort=ShadowCohort.CHALLENGER,
        parameter_hash=CHALLENGER_HASH,
        signal_session=date(2026, 9, 8),
        paper_plan=paper_plan,
        source_evaluation_id=uuid.UUID("30000000-0000-0000-0000-000000000003"),
        source_evaluation_hash="4" * 64,
        universe_release_hash="1" * 64,
        market_calendar_hash="2" * 64,
        planning_policy_hash="3" * 64,
        portfolio_policy_evidence=PortfolioPolicyEvidence(
            symbol="XYZ",
            bucket="equity",
            sessions=tuple(
                (date(2026, 6, 1) + timedelta(days=index)).isoformat() for index in range(61)
            ),
            closes=tuple(Decimal(100 + index) for index in range(61)),
            bar_content_hashes=tuple(f"{index:064x}" for index in range(1, 62)),
        ),
        selection_rank=1,
    )


def _gates() -> PaperExecutionGates:
    return PaperExecutionGates(
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=False,
        live_execution_enabled=False,
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        broker_policy_eligible=True,
        reconciliation_clean=True,
        kill_switch_engaged=False,
    )


def _observation(
    *,
    sequence: int,
    received_at: datetime,
    last: str,
    bid: str,
    ask: str,
    previous: str | None = None,
    interval_start: datetime | None = None,
    interval_low: str = "98",
    interval_min_ask: str = "100",
    interval_coverage: str = "CONSOLIDATED_MINUTE",
    provider_lag_seconds: int = 0,
) -> ShadowCycleObservation:
    cutoff = received_at - timedelta(seconds=1)
    provider_at = cutoff - timedelta(seconds=provider_lag_seconds)
    page_hashes = ("6" * 64,) if interval_start is not None else ()
    event_hashes = ("7" * 64,) if interval_start is not None else ()
    min_ask_at = cutoff - timedelta(seconds=1) if interval_start is not None else None
    evidence_hash = (
        shadow_interval_evidence_hash(
            provider="MASSIVE+ALPACA",
            feed="CONSOLIDATED_MINUTE+IEX",
            market_coverage=interval_coverage,
            requested_start=interval_start,
            requested_end=cutoff,
            page_hashes=page_hashes,
            event_hashes=event_hashes,
            event_count=len(event_hashes),
            low_trade=Decimal(interval_low),
            min_ask=Decimal(interval_min_ask),
            min_ask_at=min_ask_at,
        )
        if interval_start is not None and min_ask_at is not None
        else None
    )
    return ShadowCycleObservation(
        shadow_plan_id=_shadow_plan().id,
        program_hash=_program().program_hash,
        cohort=ShadowCohort.CHALLENGER,
        parameter_hash=CHALLENGER_HASH,
        plan_decision_hash="e" * 64,
        sequence=sequence,
        market_session=received_at.date(),
        regular_window_started_at=NOW - timedelta(minutes=15),
        regular_window_ended_at=NOW + timedelta(hours=6),
        evidence_cutoff_at=cutoff,
        received_at=received_at,
        activation=ActivationObservation(
            source="ALPACA_MARKET_DATA",
            symbol="XYZ",
            feed="iex",
            observed_at=cutoff,
            last_trade=Decimal(last),
            bid=Decimal(bid),
            ask=Decimal(ask),
            last_trade_at=provider_at,
            quote_at=provider_at,
            regular_session_open=True,
            quote_conditions=("R",),
            trade_conditions=("@",),
        ),
        gates=_gates(),
        worker_healthy=True,
        broker_healthy=True,
        reconciliation_healthy=True,
        checkpoint_hash="f" * 64,
        interval_started_at=interval_start,
        interval_ended_at=cutoff if interval_start is not None else None,
        interval_low_trade=(Decimal(interval_low) if interval_start is not None else None),
        interval_min_ask=(Decimal(interval_min_ask) if interval_start is not None else None),
        interval_min_ask_at=min_ask_at,
        interval_provider="MASSIVE+ALPACA" if interval_start is not None else None,
        interval_feed=("CONSOLIDATED_MINUTE+IEX" if interval_start is not None else None),
        interval_market_coverage=(interval_coverage if interval_start is not None else None),
        interval_page_hashes=page_hashes,
        interval_event_hashes=event_hashes,
        interval_event_count=len(event_hashes),
        interval_evidence_hash=evidence_hash,
        interval_complete=interval_start is not None,
        previous_observation_hash=previous,
    )


def test_shadow_activation_reuses_production_wait_entry_and_permanent_cancel() -> None:
    plan = _shadow_plan()
    waiting_observation = _observation(
        sequence=1, received_at=NOW, last="99", bid="98.9", ask="99.1"
    )
    waiting = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=waiting_observation,
        holding_session=0,
    )
    assert waiting.state is ShadowPlanState.WAITING
    assert waiting.reason_codes == ("ENTRY_TRIGGER_NOT_REACHED",)

    entry_observation = _observation(
        sequence=2,
        received_at=NOW + timedelta(seconds=30),
        last="100.5",
        bid="100.4",
        ask="100.6",
        previous=waiting.last_observation_hash,
    )
    pending = apply_shadow_observation(
        plan=plan,
        lifecycle=waiting,
        observation=entry_observation,
        holding_session=0,
    )
    assert pending.state is ShadowPlanState.ENTRY_PENDING
    fill_observation = _observation(
        sequence=3,
        received_at=NOW + timedelta(seconds=60),
        last="100.7",
        bid="100.6",
        ask="100.8",
        previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at,
        interval_low="100.2",
        interval_min_ask="100.7",
    )
    entered = apply_shadow_observation(
        plan=plan,
        lifecycle=pending,
        observation=fill_observation,
        holding_session=0,
    )
    assert entered.state is ShadowPlanState.OPEN
    assert entered.entry_price == Decimal("102")
    assert entered.entry_at == fill_observation.activation.quote_at
    assert entered.entry_at > pending.entry_decided_at
    assert entered.quantity == 10

    missing_interval = _observation(
        sequence=3,
        received_at=NOW + timedelta(seconds=60),
        last="100.7", bid="100.6", ask="100.8",
        previous=pending.last_observation_hash,
    )
    unproven = apply_shadow_observation(
        plan=plan, lifecycle=pending, observation=missing_interval, holding_session=0,
    )
    assert unproven.state is ShadowPlanState.INCOMPLETE
    assert unproven.reason_codes == ("SHADOW_INTERVAL_EXECUTION_EVIDENCE_INCOMPLETE",)

    missing_start = _observation(
        sequence=3,
        received_at=NOW + timedelta(seconds=60),
        last="100.7", bid="100.6", ask="100.8",
        previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at + timedelta(seconds=1),
    )
    uncovered = apply_shadow_observation(
        plan=plan, lifecycle=pending, observation=missing_start, holding_session=0,
    )
    assert uncovered.state is ShadowPlanState.INCOMPLETE
    assert uncovered.reason_codes == ("SHADOW_INTERVAL_EXECUTION_COVERAGE_GAP",)

    max_breach = _observation(
        sequence=2,
        received_at=NOW + timedelta(seconds=30),
        last="102.1",
        bid="102.0",
        ask="102.2",
        previous=waiting.last_observation_hash,
    )
    canceled = apply_shadow_observation(
        plan=plan,
        lifecycle=waiting,
        observation=max_breach,
        holding_session=0,
    )
    assert canceled.state is ShadowPlanState.CANCELED
    assert canceled.reason_codes == ("MAXIMUM_ENTRY_EXCEEDED",)


def test_shadow_observation_gap_is_permanently_incomplete_not_washed_out() -> None:
    plan = _shadow_plan()
    first_observation = _observation(sequence=1, received_at=NOW, last="99", bid="98.9", ask="99.1")
    first = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=first_observation,
        holding_session=0,
    )
    late = _observation(
        sequence=2,
        received_at=NOW + timedelta(minutes=7),
        last="100.5",
        bid="100.4",
        ask="100.6",
        previous=first.last_observation_hash,
    )
    result = apply_shadow_observation(
        plan=plan, lifecycle=first, observation=late, holding_session=0
    )
    assert result.state is ShadowPlanState.INCOMPLETE
    assert result.reason_codes == ("SHADOW_EVIDENCE_CUTOFF_GAP",)


def test_complete_five_minute_interval_does_not_poison_continuity() -> None:
    plan = _shadow_plan()
    first_observation = _observation(sequence=1, received_at=NOW, last="99", bid="98.9", ask="99.1")
    first = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=first_observation,
        holding_session=0,
    )
    next_observation = _observation(
        sequence=2,
        received_at=NOW + timedelta(minutes=5),
        last="99.2",
        bid="99.1",
        ask="99.3",
        previous=first.last_observation_hash,
        interval_start=first.last_evidence_cutoff_at,
        interval_low="98.8",
        interval_min_ask="99.1",
        provider_lag_seconds=2,
    )
    result = apply_shadow_observation(
        plan=plan, lifecycle=first, observation=next_observation, holding_session=0
    )
    assert result.state is ShadowPlanState.WAITING


def test_consolidated_interval_stop_breach_cannot_be_hidden_by_rebound() -> None:
    plan = _shadow_plan()
    trigger = _observation(
        sequence=1,
        received_at=NOW,
        last="100.5",
        bid="100.4",
        ask="100.6",
    )
    pending = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=trigger,
        holding_session=0,
    )
    fill = _observation(
        sequence=2,
        received_at=NOW + timedelta(seconds=30),
        last="101",
        bid="100.9",
        ask="101.1",
        previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at,
        interval_low="100",
        interval_min_ask="101",
    )
    entered = apply_shadow_observation(
        plan=plan,
        lifecycle=pending,
        observation=fill,
        holding_session=0,
    )
    assert entered.state is ShadowPlanState.OPEN

    rebound = _observation(
        sequence=3,
        received_at=NOW + timedelta(seconds=60),
        last="101",
        bid="100.9",
        ask="101.1",
        previous=entered.last_observation_hash,
        interval_start=entered.last_evidence_cutoff_at,
        interval_low="94",
        interval_min_ask="96",
    )
    stopped = apply_shadow_observation(
        plan=plan,
        lifecycle=entered,
        observation=rebound,
        holding_session=1,
        highest_complete_close=Decimal("101"),
        highest_complete_close_at=NOW,
        event_snapshot_current=True,
    )
    assert stopped.state is ShadowPlanState.CLOSED
    assert stopped.exit_reason == "PROTECTIVE_STOP"
    assert stopped.exit_price == Decimal("94")
    assert stopped.realized_pnl == Decimal("-80")


def test_partial_reduction_pnl_is_retained_across_later_exit_cycles() -> None:
    plan = _shadow_plan()
    trigger = _observation(sequence=1, received_at=NOW, last="100.5", bid="100.4", ask="100.6")
    pending = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=trigger,
        holding_session=0,
    )
    fill = _observation(
        sequence=2,
        received_at=NOW + timedelta(seconds=30),
        last="101",
        bid="100.9",
        ask="101.1",
        previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at,
        interval_low="100",
        interval_min_ask="101",
    )
    lifecycle = apply_shadow_observation(
        plan=plan, lifecycle=pending, observation=fill, holding_session=0
    )
    target = _observation(
        sequence=3,
        received_at=NOW + timedelta(seconds=60),
        last="114",
        bid="113.9",
        ask="114.1",
        previous=lifecycle.last_observation_hash,
        interval_start=lifecycle.last_evidence_cutoff_at,
        interval_low="113",
        interval_min_ask="113.5",
    )
    lifecycle = apply_shadow_observation(
        plan=plan,
        lifecycle=lifecycle,
        observation=target,
        holding_session=1,
        highest_complete_close=Decimal("113"),
        highest_complete_close_at=target.evidence_cutoff_at,
        event_snapshot_current=True,
    )
    assert lifecycle.pending_exit_command is not None
    reduction = _observation(
        sequence=4,
        received_at=NOW + timedelta(seconds=90),
        last="112",
        bid="111.9",
        ask="112.1",
        previous=lifecycle.last_observation_hash,
        interval_start=lifecycle.last_evidence_cutoff_at,
        interval_low="112",
        interval_min_ask="112.1",
    )
    lifecycle = apply_shadow_observation(
        plan=plan,
        lifecycle=lifecycle,
        observation=reduction,
        holding_session=1,
        highest_complete_close=Decimal("113"),
        highest_complete_close_at=target.evidence_cutoff_at,
        event_snapshot_current=True,
    )
    assert lifecycle.state is ShadowPlanState.REDUCED
    first_realized = lifecycle.realized_pnl
    assert first_realized > 0
    later = _observation(
        sequence=5,
        received_at=NOW + timedelta(seconds=120),
        last="111",
        bid="110.9",
        ask="111.1",
        previous=lifecycle.last_observation_hash,
        interval_start=lifecycle.last_evidence_cutoff_at,
        interval_low="110",
        interval_min_ask="110.5",
    )
    lifecycle = apply_shadow_observation(
        plan=plan,
        lifecycle=lifecycle,
        observation=later,
        holding_session=1,
        highest_complete_close=Decimal("113"),
        highest_complete_close_at=target.evidence_cutoff_at,
        event_snapshot_current=True,
    )
    assert lifecycle.realized_pnl == first_realized


def _outcomes(cohort: ShadowCohort, count: int, value: str) -> tuple[ShadowOutcome, ...]:
    return tuple(
        ShadowOutcome(
            plan_id=uuid.uuid5(uuid.NAMESPACE_URL, f"{cohort}:{index}"),
            program_id=_program().id,
            program_hash=_program().program_hash,
            cohort=cohort,
            parameter_hash=BASE_HASH if cohort is ShadowCohort.BASE else CHALLENGER_HASH,
            plan_decision_hash=_hash_for(index + 100, cohort),
            entry_at=NOW + timedelta(days=index),
            exit_at=NOW + timedelta(days=index, hours=1),
            exit_session=date(2026, 9, 8 + index % 6),
            realized_r=Decimal(value),
            gross_return=Decimal(value) / Decimal("10"),
            maximum_drawdown_r=Decimal("0"),
            source_observation_hashes=(_hash_for(index, cohort),),
        )
        for index in range(count)
    )


def _hash_for(index: int, cohort: ShadowCohort) -> str:
    import hashlib

    return hashlib.sha256(f"{cohort}:{index}".encode()).hexdigest()


def _equity_curve(
    cohort: ShadowCohort, *, ending_equity: str = "100100"
) -> tuple[ShadowEquityPoint, ...]:
    return (
        ShadowEquityPoint(
            observed_at=_program().frozen_at,
            equity=_program().initial_equity,
            source_hash=_program().initial_checkpoint_hash,
        ),
        ShadowEquityPoint(
            observed_at=NOW,
            equity=Decimal(ending_equity),
            source_hash=_hash_for(1000, cohort),
        ),
    )


def test_only_complete_prospective_evidence_can_qualify_for_paper() -> None:
    # Autopilot v2 bar (docs/19 section 6): >= 250 trades, avg R >= +0.15 and
    # >= Base + 0.10, not below holding the core ETF over the same window.
    outcomes = (
        *_outcomes(ShadowCohort.BASE, 10, "0.4"),
        *_outcomes(ShadowCohort.CHALLENGER, 250, "0.6"),
    )
    context = ShadowPromotionContext(
        holdout_sessions=15,
        expected_base_plan_ids=tuple(item.plan_id for item in outcomes[:10]),
        expected_challenger_plan_ids=tuple(item.plan_id for item in outcomes[10:]),
        expected_outcome_plan_ids=tuple(item.plan_id for item in outcomes),
        terminal_plan_ids=tuple(item.plan_id for item in outcomes),
        incomplete_plan_ids=(),
        complete_session_dates=tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(15)),
        expected_session_dates=tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(15)),
        universe_release_hashes=tuple("1" * 64 for _ in range(15)),
        market_calendar_hash="2" * 64,
        planning_policy_hash="3" * 64,
        risk_envelope_hash=RISK_HASH,
        current_risk_envelope_hash=RISK_HASH,
        checkpoint_status="CLEAR",
        checkpoint_observed_at=NOW - timedelta(minutes=1),
        real_paper_open_positions=0,
        real_paper_nonterminal_entries=0,
        circuit_breaker_open=False,
        base_equity_curve=_equity_curve(ShadowCohort.BASE),
        challenger_equity_curve=_equity_curve(ShadowCohort.CHALLENGER),
        core_only_return=Decimal("0.001"),  # equal to the challenger's +0.1%
    )
    result = assess_shadow_promotion(
        program=_program(), outcomes=outcomes, context=context, now=NOW
    )
    assert result.status == "QUALIFIED", result.reason_codes
    assert result.metrics["autopilot_policy_version"] == "paper-auto-promotion-v2"
    assert result.metrics["core_only"] == {"symbol": "QQQ", "return": "0.001"}
    assert result.promotable
    assert result.complete
    assert not result.paper_authority
    assert not result.live_authority

    day_ten = assess_shadow_promotion(
        program=_program(),
        outcomes=outcomes,
        context=replace(
            context,
            holdout_sessions=10,
            complete_session_dates=context.complete_session_dates[:10],
            expected_session_dates=context.expected_session_dates[:10],
            universe_release_hashes=context.universe_release_hashes[:10],
        ),
        now=NOW,
    )
    assert day_ten.status == "INCOMPLETE"
    assert "SHADOW_HOLDOUT_SESSIONS_INSUFFICIENT" in day_ten.reason_codes

    insufficient_outcomes = (
        *_outcomes(ShadowCohort.BASE, 10, "0.4"),
        *_outcomes(ShadowCohort.CHALLENGER, 249, "0.6"),
    )
    mature_insufficient = assess_shadow_promotion(
        program=_program(),
        outcomes=insufficient_outcomes,
        context=replace(
            context,
            expected_base_plan_ids=tuple(
                item.plan_id for item in insufficient_outcomes[:10]
            ),
            expected_challenger_plan_ids=tuple(
                item.plan_id for item in insufficient_outcomes[10:]
            ),
            expected_outcome_plan_ids=tuple(
                item.plan_id for item in insufficient_outcomes
            ),
            terminal_plan_ids=tuple(item.plan_id for item in insufficient_outcomes),
        ),
        now=NOW,
    )
    assert mature_insufficient.status == "REJECTED"
    assert mature_insufficient.complete
    assert "SHADOW_CHALLENGER_TRADES_INSUFFICIENT" in mature_insufficient.reason_codes

    # Envelope: portfolio return alone no longer rejects; average R less than
    # Base + 0.10 does (v2 improvement bar).
    weaker_outcomes = (
        *_outcomes(ShadowCohort.BASE, 10, "0.55"),
        *_outcomes(ShadowCohort.CHALLENGER, 250, "0.6"),
    )
    below_base = assess_shadow_promotion(
        program=_program(),
        outcomes=weaker_outcomes,
        context=replace(
            context,
            expected_base_plan_ids=tuple(item.plan_id for item in weaker_outcomes[:10]),
            expected_challenger_plan_ids=tuple(item.plan_id for item in weaker_outcomes[10:]),
            expected_outcome_plan_ids=tuple(item.plan_id for item in weaker_outcomes),
            terminal_plan_ids=tuple(item.plan_id for item in weaker_outcomes),
        ),
        now=NOW,
    )
    assert below_base.status == "REJECTED"
    assert below_base.reason_codes == ("SHADOW_CHALLENGER_AVERAGE_R_IMPROVEMENT_INSUFFICIENT",)

    # Standing challenger: losing to "hold the core ETF only" rejects; a missing
    # core benchmark keeps the verdict incomplete (never a pass).
    below_core = assess_shadow_promotion(
        program=_program(), outcomes=outcomes,
        context=replace(context, core_only_return=Decimal("0.0011")), now=NOW,
    )
    assert below_core.status == "REJECTED"
    assert below_core.reason_codes == ("SHADOW_CHALLENGER_BELOW_CORE_ONLY",)
    no_core = assess_shadow_promotion(
        program=_program(), outcomes=outcomes,
        context=replace(context, core_only_return=None), now=NOW,
    )
    assert no_core.status == "INCOMPLETE"
    assert no_core.reason_codes == ("SHADOW_CHALLENGER_CORE_ONLY_BENCHMARK_UNAVAILABLE",)
    assert no_core.metrics["core_only"] == {"symbol": "QQQ", "return": None}

    synchronized_times = (
        _program().frozen_at,
        NOW - timedelta(minutes=1),
        NOW,
    )
    stressed = assess_shadow_promotion(
        program=_program(),
        outcomes=outcomes,
        context=replace(
            context,
            base_equity_curve=tuple(
                ShadowEquityPoint(
                    observed_at=observed_at,
                    equity=Decimal("100000"),
                    source_hash=_hash_for(1100 + index, ShadowCohort.BASE),
                )
                for index, observed_at in enumerate(synchronized_times)
            ),
            challenger_equity_curve=tuple(
                ShadowEquityPoint(
                    observed_at=observed_at,
                    equity=equity,
                    source_hash=_hash_for(1200 + index, ShadowCohort.CHALLENGER),
                )
                for index, (observed_at, equity) in enumerate(
                    zip(
                        synchronized_times,
                        (
                            Decimal("100000"),
                            Decimal("103000"),
                            Decimal("97000"),
                        ),
                        strict=True,
                    )
                )
            ),
        ),
        now=NOW,
    )
    assert stressed.status == "REJECTED"
    # 6,000 USD drawdown / (100,000 * 0.5% per-trade risk) = 12R.
    assert stressed.metrics["challenger"]["portfolio_drawdown_r"] == "12"
    # 103,000 -> 97,000 is a 5.8% drawdown vs a flat Base: worse by > 2pp.
    assert stressed.metrics["challenger"]["portfolio_drawdown_fraction"].startswith("0.0582")
    # 100,000 -> 97,000 also loses to the flat core-only benchmark.
    assert stressed.reason_codes == (
        "SHADOW_CHALLENGER_BELOW_CORE_ONLY", "SHADOW_CHALLENGER_DRAWDOWN_DEGRADED",
    )


def test_missing_or_ambiguous_prospective_evidence_is_incomplete() -> None:
    outcomes = _outcomes(ShadowCohort.CHALLENGER, 12, "0.6")
    context = ShadowPromotionContext(
        holdout_sessions=12,
        expected_base_plan_ids=(uuid.uuid4(),),
        expected_challenger_plan_ids=tuple(item.plan_id for item in outcomes),
        expected_outcome_plan_ids=tuple(item.plan_id for item in outcomes),
        terminal_plan_ids=tuple(item.plan_id for item in outcomes),
        incomplete_plan_ids=(outcomes[0].plan_id,),
        complete_session_dates=tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(11)),
        expected_session_dates=tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(12)),
        universe_release_hashes=tuple("1" * 64 for _ in range(12)),
        market_calendar_hash="2" * 64,
        planning_policy_hash="3" * 64,
        risk_envelope_hash=RISK_HASH,
        current_risk_envelope_hash=RISK_HASH,
        checkpoint_status="CLEAR",
        checkpoint_observed_at=NOW - timedelta(minutes=1),
        real_paper_open_positions=0,
        real_paper_nonterminal_entries=0,
        circuit_breaker_open=False,
        base_equity_curve=_equity_curve(ShadowCohort.BASE),
        challenger_equity_curve=_equity_curve(ShadowCohort.CHALLENGER),
        concurrency_ambiguous=True,
    )
    result = assess_shadow_promotion(
        program=_program(), outcomes=outcomes, context=context, now=NOW
    )
    assert result.status == "INCOMPLETE"
    assert not result.promotable
    assert "SHADOW_CONCURRENCY_AMBIGUOUS" in result.reason_codes
    assert "SHADOW_PLAN_COVERAGE_INCOMPLETE" in result.reason_codes


def _zero_trade_promotion_context(*, sessions: int = 15) -> ShadowPromotionContext:
    program = _program()
    assessed_at = NOW + timedelta(days=30)
    dates = tuple(program.holdout_started_on + timedelta(days=i) for i in range(sessions))
    curve = (
        ShadowEquityPoint(
            observed_at=program.frozen_at,
            equity=program.initial_equity,
            source_hash=program.initial_checkpoint_hash,
        ),
        ShadowEquityPoint(
            observed_at=assessed_at,
            equity=program.initial_equity,
            source_hash="e" * 64,
        ),
    )
    return ShadowPromotionContext(
        holdout_sessions=sessions,
        expected_base_plan_ids=(),
        expected_challenger_plan_ids=(),
        expected_outcome_plan_ids=(),
        terminal_plan_ids=(),
        incomplete_plan_ids=(),
        complete_session_dates=dates,
        expected_session_dates=dates,
        universe_release_hashes=(program.universe_release_hash,),
        market_calendar_hash=program.market_calendar_hash,
        planning_policy_hash=program.planning_policy_hash,
        risk_envelope_hash=program.risk_envelope_hash,
        current_risk_envelope_hash=program.risk_envelope_hash,
        checkpoint_status="CLEAR",
        checkpoint_observed_at=assessed_at,
        real_paper_open_positions=0,
        real_paper_nonterminal_entries=0,
        circuit_breaker_open=False,
        base_equity_curve=curve,
        challenger_equity_curve=curve,
        core_only_return=Decimal("0"),  # flat core over a flat window
    )


@pytest.mark.parametrize("has_terminal_unfilled_plan", (False, True))
def test_complete_zero_trade_window_rejects_and_can_end_generation(
    has_terminal_unfilled_plan: bool,
) -> None:
    context = _zero_trade_promotion_context()
    if has_terminal_unfilled_plan:
        plan_id = uuid.uuid4()
        context = replace(
            context,
            expected_challenger_plan_ids=(plan_id,),
            terminal_plan_ids=(plan_id,),
        )
    result = assess_shadow_promotion(
        program=_program(), outcomes=(), context=context, now=NOW + timedelta(days=30)
    )
    assert result.status == "REJECTED"
    assert result.complete and not result.promotable
    assert "SHADOW_CHALLENGER_TRADES_INSUFFICIENT" in result.reason_codes
    assert "SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE" in result.reason_codes


@pytest.mark.parametrize("sessions", (1, 10))
def test_zero_trade_generation_keeps_collecting_before_fixed_window(sessions: int) -> None:
    result = assess_shadow_promotion(
        program=_program(),
        outcomes=(),
        context=_zero_trade_promotion_context(sessions=sessions),
        now=NOW + timedelta(days=30),
    )
    assert result.status == "INCOMPLETE"
    assert not result.complete and not result.promotable
    assert "SHADOW_HOLDOUT_SESSIONS_INSUFFICIENT" in result.reason_codes


@pytest.mark.parametrize(
    "missing",
    ("session", "nonterminal_plan", "incomplete_plan", "equity", "source", "frozen_risk"),
)
def test_zero_trade_window_requires_complete_evidence_before_rejection(missing: str) -> None:
    context = _zero_trade_promotion_context()
    plan_id = uuid.uuid4()
    if missing == "session":
        context = replace(context, complete_session_dates=context.complete_session_dates[:-1])
    elif missing == "nonterminal_plan":
        context = replace(context, expected_challenger_plan_ids=(plan_id,))
    elif missing == "incomplete_plan":
        context = replace(context, incomplete_plan_ids=(plan_id,))
    elif missing == "equity":
        context = replace(context, challenger_equity_curve=())
    elif missing == "source":
        context = replace(context, universe_release_hashes=())
    else:
        context = replace(context, risk_envelope_hash="d" * 64)
    result = assess_shadow_promotion(
        program=_program(), outcomes=(), context=context, now=NOW + timedelta(days=30)
    )
    assert result.status == "INCOMPLETE"
    assert not result.complete and not result.promotable


@pytest.mark.parametrize("otherwise_qualified", (False, True))
@pytest.mark.parametrize("blocker", ("checkpoint", "positions", "entries", "circuit", "risk"))
def test_switch_safety_blocks_promotion_but_not_completed_rejected_generation(
    otherwise_qualified: bool, blocker: str
) -> None:
    context = _zero_trade_promotion_context()
    outcomes = _outcomes(ShadowCohort.CHALLENGER, 250, "0.6") if otherwise_qualified else ()
    context = replace(
        context,
        expected_challenger_plan_ids=tuple(item.plan_id for item in outcomes),
        expected_outcome_plan_ids=tuple(item.plan_id for item in outcomes),
        terminal_plan_ids=tuple(item.plan_id for item in outcomes),
    )
    if blocker == "checkpoint":
        context = replace(context, checkpoint_status="UNAVAILABLE", checkpoint_observed_at=NOW)
    elif blocker == "positions":
        context = replace(context, real_paper_open_positions=1)
    elif blocker == "entries":
        context = replace(context, real_paper_nonterminal_entries=1)
    elif blocker == "circuit":
        context = replace(context, circuit_breaker_open=True)
    else:
        context = replace(context, current_risk_envelope_hash="d" * 64)
    result = assess_shadow_promotion(
        program=_program(), outcomes=outcomes, context=context, now=NOW + timedelta(days=30)
    )
    assert result.status == ("INCOMPLETE" if otherwise_qualified else "REJECTED")
    assert result.complete is not otherwise_qualified
    assert not result.promotable


def test_complete_all_breakeven_window_without_base_rejects_non_positive_r() -> None:
    context = _zero_trade_promotion_context()
    outcomes = _outcomes(ShadowCohort.CHALLENGER, 250, "0")
    context = replace(
        context,
        expected_challenger_plan_ids=tuple(item.plan_id for item in outcomes),
        expected_outcome_plan_ids=tuple(item.plan_id for item in outcomes),
        terminal_plan_ids=tuple(item.plan_id for item in outcomes),
    )
    result = assess_shadow_promotion(
        program=_program(), outcomes=outcomes, context=context, now=NOW + timedelta(days=30)
    )
    assert result.status == "REJECTED" and result.complete
    assert "SHADOW_CHALLENGER_AVERAGE_R_BELOW_MINIMUM" in result.reason_codes
    assert "SHADOW_CHALLENGER_PROFIT_FACTOR_UNAVAILABLE" in result.reason_codes


def test_missing_core_benchmark_delays_a_passing_challenger_only() -> None:
    """A missing QQQ close can never pass, but must not keep a rejected generation alive."""
    context = replace(_zero_trade_promotion_context(), core_only_return=None)
    rejected = assess_shadow_promotion(
        program=_program(), outcomes=(), context=context, now=NOW + timedelta(days=30)
    )
    assert rejected.status == "REJECTED" and rejected.complete
    assert "SHADOW_CHALLENGER_CORE_ONLY_BENCHMARK_UNAVAILABLE" not in rejected.reason_codes
    outcomes = _outcomes(ShadowCohort.CHALLENGER, 250, "0.6")
    passing = replace(
        context,
        expected_challenger_plan_ids=tuple(item.plan_id for item in outcomes),
        expected_outcome_plan_ids=tuple(item.plan_id for item in outcomes),
        terminal_plan_ids=tuple(item.plan_id for item in outcomes),
    )
    delayed = assess_shadow_promotion(
        program=_program(), outcomes=outcomes, context=passing, now=NOW + timedelta(days=30)
    )
    assert delayed.status == "INCOMPLETE" and not delayed.complete and not delayed.promotable
    assert delayed.reason_codes == ("SHADOW_CHALLENGER_CORE_ONLY_BENCHMARK_UNAVAILABLE",)


def test_shadow_program_and_plan_cannot_receive_execution_authority() -> None:
    program = _program()
    try:
        replace(program, paper_authority=True)
    except ValueError:
        pass
    else:
        raise AssertionError("Shadow program unexpectedly accepted Paper authority.")


def test_shadow_hashes_are_stable_across_postgres_numeric_scale() -> None:
    program = _program()
    round_tripped = replace(
        program,
        initial_equity=Decimal("100000.00000000"),
        initial_cash=Decimal("100000.00000000"),
        initial_buying_power=Decimal("100000.00000000"),
    )
    assert round_tripped.program_hash == program.program_hash


def test_0027_migration_is_append_only_and_authority_false() -> None:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    command.upgrade(config, "0026_execution_starvation:head", sql=True)
    sql = output.getvalue()
    for table in (
        "paper_shadow_challenger_programs",
        "paper_shadow_challenger_evaluations",
        "paper_shadow_challenger_session_runs",
        "paper_shadow_challenger_plans",
        "paper_shadow_challenger_observations",
        "paper_shadow_challenger_entry_claims",
        "paper_shadow_challenger_lifecycle_events",
        "paper_shadow_challenger_outcomes",
        "paper_shadow_challenger_assessments",
        "paper_shadow_challenger_promotions",
    ):
        assert f"CREATE TABLE {table}" in sql
        assert f"CREATE TRIGGER {table}_append_only" in sql
        assert f"CREATE TRIGGER {table}_no_truncate" in sql
    assert "CHECK (paper_authority = false)" in sql
    assert "CHECK (live_authority = false)" in sql
    assert "DROP TABLE" not in sql
