from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_champion_workflow import FakeSource as _ChampionFakeSource
from test_champion_workflow import _sessions as _champion_sessions

from swing_trading_assistant.paper_worker_runtime import ProviderShadowPlanContextSource
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan, PortfolioSnapshot
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence
from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaIntervalQuote,
    AlpacaIntervalQuotes,
    AlpacaIntervalTrade,
    AlpacaIntervalTrades,
)
from swing_trading_assistant.providers.alpha_vantage import AlphaVantageEarningsEvent
from swing_trading_assistant.providers.massive import (
    MassiveMinuteBar,
    MassiveMinuteBarsResponse,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.champion_v1.models import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    CALENDAR_COVERAGE_INSUFFICIENT,
    FrozenShadowProgram,
    ShadowCohort,
    ShadowCycleCursor,
    ShadowEvaluation,
    ShadowIntervalSettlementFacts,
    ShadowLifecycle,
    ShadowNominationDeferred,
    ShadowPendingSettlement,
    ShadowPlan,
    ShadowPlanningRun,
    ShadowPlanState,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    ShadowValuationRequest,
    shadow_interval_evidence_hash,
    shadow_plan_id,
    shadow_program_id,
)
from swing_trading_assistant.strategy.shadow_repository import (
    PostgresShadowChallengerRepository,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ProviderShadowIntervalSource,
    ShadowClosePlanInputs,
    ShadowClosePlanner,
    ShadowClosePlanResult,
    ShadowGovernanceRunner,
    ShadowIntervalEvidence,
    ShadowObservationRunner,
    ShadowPlanCycleContext,
    ShadowSourceEvaluation,
    ShadowWorkerEvidence,
)

NOW = datetime(2026, 9, 8, 14, 0, tzinfo=UTC)
BASE_HASH = DEFAULT_PARAMETERS.parameter_hash
CHALLENGER_PARAMETERS = replace(DEFAULT_PARAMETERS, confirmation_minimum=3)
CHALLENGER_HASH = CHALLENGER_PARAMETERS.parameter_hash


def _plan() -> ShadowPlan:
    hypothesis_id = uuid.UUID("10000000-0000-0000-0000-000000000001")
    trial_id = uuid.UUID("20000000-0000-0000-0000-000000000002")
    program = FrozenShadowProgram(
        id=shadow_program_id(hypothesis_id=hypothesis_id, source_trial_id=trial_id),
        hypothesis_id=hypothesis_id,
        source_trial_id=trial_id,
        strategy_id="champion_trend_pullback",
        base_strategy_version="1.3.0",
        base_parameter_hash=BASE_HASH,
        challenger_parameter_hash=CHALLENGER_HASH,
        challenger_parameters=CHALLENGER_PARAMETERS.as_json_value(),
        risk_envelope_hash="c" * 64,
        universe_release_hash="d" * 64,
        market_calendar_hash="e" * 64,
        planning_policy_hash="f" * 64,
        historical_evidence_hash="1" * 64,
        initial_checkpoint_hash="9" * 64,
        initial_equity=Decimal("100000"),
        initial_cash=Decimal("100000"),
        initial_buying_power=Decimal("100000"),
        holdout_started_on=date(2026, 9, 4),
        holdout_planning_ends_on=date(2026, 9, 24),
        frozen_at=datetime(2026, 9, 3, 20, tzinfo=UTC),
    )
    paper = PaperTradePlan(
        strategy_id=program.strategy_id,
        strategy_version="1.3.0",
        portfolio="CHAMPION_PAPER",
        symbol="XYZ",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("100000"),
        settled_unreserved_cash=Decimal("100000"),
        risk_budget=Decimal("250"),
        notional_cap=Decimal("10000"),
        sizing_risk_per_share=Decimal("5"),
        quantity=10,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("100"),
        maximum_entry=Decimal("102"),
        initial_stop=Decimal("95"),
        pullback_low=Decimal("94"),
        planned_risk=Decimal("70"),
        maximum_notional=Decimal("1020"),
        valid_from=NOW - timedelta(minutes=15),
        expires_at=NOW + timedelta(hours=6),
        exit_lifecycle=ExitLifecycle(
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
        ),
        setup_key="champion_trend_pullback:1.3.0:XYZ:2026-09-04:2026-09-05",
        decision_hash="2" * 64,
    )
    return ShadowPlan(
        id=shadow_plan_id(
            program_id=program.id,
            cohort=ShadowCohort.BASE,
            decision_hash=paper.decision_hash,
        ),
        program=program,
        cohort=ShadowCohort.BASE,
        parameter_hash=program.base_parameter_hash,
        signal_session=date(2026, 9, 4),
        selection_rank=1,
        paper_plan=paper,
        source_evaluation_id=uuid.UUID("30000000-0000-0000-0000-000000000003"),
        source_evaluation_hash="3" * 64,
        universe_release_hash="4" * 64,
        market_calendar_hash=program.market_calendar_hash,
        planning_policy_hash=program.planning_policy_hash,
        portfolio_policy_evidence=PortfolioPolicyEvidence(
            symbol="XYZ",
            bucket="core_technology",
            sessions=tuple(
                (date(2026, 1, 1) + timedelta(days=index)).isoformat() for index in range(61)
            ),
            closes=tuple(Decimal(100 + index) for index in range(61)),
            bar_content_hashes=tuple(f"{index:064x}" for index in range(61)),
        ),
    )


class _Repository:
    def pending_valuation_requests(self, *, now: datetime) -> tuple[ShadowValuationRequest, ...]:
        del now
        return ()

    def append_valuation_mark(self, mark: ShadowValuationMark) -> bool:
        del mark
        return True

    def __init__(
        self,
        plans: tuple[ShadowPlan, ...],
        lifecycle: ShadowLifecycle | None = None,
        expired_plans: int = 0,
        close_on_finalize: bool = False,
    ) -> None:
        self.plans = plans
        self.lifecycle = lifecycle or ShadowLifecycle()
        self.expired_plans = expired_plans
        self.close_on_finalize = close_on_finalize
        self.finalized = False
        self.facts: list[ShadowRawCycleFacts] = []
        self.pending_cycles: list[ShadowPendingSettlement] = []

    def next_nomination(self, *, now: datetime) -> None:
        del now
        return None

    def nominate_program(self, nomination: object) -> FrozenShadowProgram | None:
        del nomination
        return None

    def active_program(self) -> FrozenShadowProgram | None:
        return self.plans[0].program if self.plans else None

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]:
        program = self.active_program()
        return () if program is None else (program,)

    def append_plan(self, plan: ShadowPlan, *, created_at: datetime) -> bool:
        del plan, created_at
        return True

    def completed_planning_pair(
        self, *, program_id: uuid.UUID, signal_session: date
    ) -> None:
        del program_id, signal_session
        return None

    def persist_planning_pair(
        self,
        *,
        runs: tuple[ShadowPlanningRun, ...],
        evaluations: tuple[ShadowEvaluation, ...],
        plans: tuple[ShadowPlan, ...],
        created_at: datetime,
    ) -> tuple[int, int]:
        del runs, evaluations, created_at
        return (
            sum(plan.cohort is ShadowCohort.BASE for plan in plans),
            sum(plan.cohort is ShadowCohort.CHALLENGER for plan in plans),
        )

    def pending_plans(self, *, now: datetime) -> tuple[ShadowPlan, ...]:
        del now
        return self.plans

    def pending_plan_cursors(self, *, now: datetime) -> tuple[ShadowCycleCursor, ...]:
        del now
        if self.close_on_finalize and self.finalized:
            return ()
        if self.lifecycle.state in {
            ShadowPlanState.CLOSED,
            ShadowPlanState.CANCELED,
            ShadowPlanState.INCOMPLETE,
        }:
            return ()
        return tuple(ShadowCycleCursor(plan=plan, lifecycle=self.lifecycle) for plan in self.plans)

    def expire_waiting_plans(self, *, now: datetime) -> int:
        del now
        return self.expired_plans

    def append_cycle_facts(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowLifecycle:
        assert plan_id == self.plans[0].id
        self.facts.append(facts)
        return ShadowLifecycle()

    def capture_realtime_cycle(
        self, *, plan_id: uuid.UUID, facts: ShadowRawCycleFacts
    ) -> ShadowPendingSettlement:
        assert plan_id == self.plans[0].id
        if self.pending_cycles:
            return self.pending_cycles[0]
        pending = ShadowPendingSettlement(
            id=uuid.uuid5(uuid.NAMESPACE_URL, facts.fact_hash),
            plan_id=plan_id,
            sequence=1,
            previous_raw_cycle_hash=None,
            raw_cycle_hash=facts.fact_hash,
            facts=facts,
        )
        self.pending_cycles.append(pending)
        return pending

    def pending_settlements(self, *, now: datetime) -> tuple[ShadowPendingSettlement, ...]:
        del now
        return tuple(self.pending_cycles)

    def finalize_cycle(
        self,
        *,
        raw_cycle_id: uuid.UUID,
        settlement: ShadowIntervalSettlementFacts,
    ) -> ShadowLifecycle:
        pending = next(item for item in self.pending_cycles if item.id == raw_cycle_id)
        self.pending_cycles.remove(pending)
        self.facts.append(
            replace(
                pending.facts,
                received_at=settlement.settled_at,
                interval_started_at=settlement.interval_started_at,
                interval_ended_at=settlement.interval_ended_at,
                interval_low_trade=settlement.interval_low_trade,
                interval_min_ask=settlement.interval_min_ask,
                interval_min_ask_at=settlement.interval_min_ask_at,
                interval_provider=settlement.interval_provider,
                interval_feed=settlement.interval_feed,
                interval_market_coverage=settlement.interval_market_coverage,
                interval_page_hashes=settlement.interval_page_hashes,
                interval_event_hashes=settlement.interval_event_hashes,
                interval_event_count=settlement.interval_event_count,
                interval_evidence_hash=settlement.interval_evidence_hash,
                interval_complete=True,
            )
        )
        if self.close_on_finalize:
            self.finalized = True
        return self.lifecycle

    def assessment_input(self, *, program_id: uuid.UUID, now: datetime) -> None:
        del program_id, now
        return None

    def persist_assessment(self, assessment: object) -> bool:
        del assessment
        return True


class _Contexts:
    def __init__(self, context: ShadowPlanCycleContext | None) -> None:
        self.context = context

    def context_for_plan(self, *, plan: ShadowPlan, now: datetime) -> ShadowPlanCycleContext | None:
        del plan, now
        return self.context


class _TimestampContexts:
    def __init__(self, *, event_deadline: datetime) -> None:
        self.event_deadline = event_deadline
        self.calls: list[datetime] = []

    def context_for_plan(self, *, plan: ShadowPlan, now: datetime) -> ShadowPlanCycleContext:
        del plan
        self.calls.append(now)
        return ShadowPlanCycleContext(
            market_session=NOW.date(),
            regular_window_started_at=NOW - timedelta(minutes=30),
            regular_window_ended_at=NOW + timedelta(hours=6),
            data_eligible=True,
            event_eligible=now < self.event_deadline,
            research_eligible=True,
            cash_eligible=True,
            exposure_eligible=True,
            event_snapshot_current=True,
            mandatory_event_exit_due=now >= self.event_deadline,
        )


class _Quotes:
    def __init__(self, snapshot: AlpacaActivationSnapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0

    def activation_snapshots(self, symbols: Sequence[str]) -> dict[str, AlpacaActivationSnapshot]:
        self.calls += 1
        assert symbols == ("XYZ",)
        return {"XYZ": self.snapshot}


class _Intervals:
    def valuation_marks(
        self, *, requests: Sequence[ShadowValuationRequest], queried_at: datetime
    ) -> tuple[ShadowValuationMark, ...]:
        del requests, queried_at
        return ()

    def __init__(
        self,
        evidence: ShadowIntervalEvidence | None,
        *,
        realtime: ShadowIntervalEvidence | None = None,
    ) -> None:
        self.evidence = evidence
        self.realtime = evidence if realtime is None else realtime
        self.calls = 0
        self.realtime_calls = 0

    def realtime_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        del cursor, context, observed_until
        self.realtime_calls += 1
        return self.realtime

    def interval_evidence(
        self,
        *,
        cursor: ShadowCycleCursor,
        context: ShadowPlanCycleContext,
        observed_until: datetime,
    ) -> ShadowIntervalEvidence | None:
        del cursor, context, observed_until
        self.calls += 1
        return self.evidence


class _HistoricalAlpaca:
    def __init__(self) -> None:
        self.trade_calls: list[tuple[datetime, datetime]] = []
        self.quote_calls: list[tuple[datetime, datetime]] = []

    def interval_trades(
        self,
        symbols: Sequence[str],
        *,
        start: datetime,
        end: datetime,
    ) -> AlpacaIntervalTrades:
        assert tuple(symbols) == ("XYZ",)
        self.trade_calls.append((start, end))
        item = AlpacaIntervalTrade(
            symbol="XYZ",
            trade_id=1,
            exchange="V",
            price=Decimal("99.5"),
            size=10,
            trade_at=end - timedelta(seconds=1),
            conditions=("@",),
            tape="C",
        )
        return AlpacaIntervalTrades(
            symbols=("XYZ",),
            feed="iex",
            started_at=start,
            ended_at=end,
            trades={"XYZ": (item,)},
            page_count=1,
            page_hashes=("6" * 64,),
            source_hash="7" * 64,
        )

    def interval_quotes(
        self,
        symbols: Sequence[str],
        *,
        start: datetime,
        end: datetime,
    ) -> AlpacaIntervalQuotes:
        assert tuple(symbols) == ("XYZ",)
        self.quote_calls.append((start, end))
        item = AlpacaIntervalQuote(
            symbol="XYZ",
            ask_exchange="V",
            ask=Decimal("100.1"),
            ask_size=2,
            bid_exchange="V",
            bid=Decimal("100"),
            bid_size=3,
            quote_at=end - timedelta(seconds=2),
            conditions=("R",),
            tape="C",
        )
        return AlpacaIntervalQuotes(
            symbols=("XYZ",),
            feed="iex",
            started_at=start,
            ended_at=end,
            quotes={"XYZ": (item,)},
            page_count=1,
            page_hashes=("8" * 64,),
            source_hash="9" * 64,
        )


class _HistoricalMassive:
    def __init__(self, *, omit_last: bool = False) -> None:
        self.omit_last = omit_last
        self.calls: list[tuple[datetime, datetime]] = []

    def minute_bars_response(
        self, symbol: str, *, start: datetime, end: datetime
    ) -> MassiveMinuteBarsResponse:
        assert symbol == "XYZ"
        self.calls.append((start, end))
        minute_end = (end + timedelta(milliseconds=1)).replace(second=0, microsecond=0)
        starts: list[datetime] = []
        current = start
        while current < minute_end:
            starts.append(current)
            current += timedelta(minutes=1)
        if self.omit_last:
            starts = starts[:-1]
        bars = tuple(
            MassiveMinuteBar(
                started_at=value,
                open=Decimal("100"),
                high=Decimal("101"),
                low=Decimal("94" if index == 0 else "99"),
                close=Decimal("100"),
                volume=Decimal("1000"),
                vwap=Decimal("100"),
                transactions=10,
            )
            for index, value in enumerate(starts)
        )
        return MassiveMinuteBarsResponse(
            symbol="XYZ",
            status="DELAYED",
            requested_started_at=start,
            requested_ended_at=end,
            bars=bars,
            source_scope="CONSOLIDATED_MINUTE_ENVELOPE_CONSERVATIVE",
            response_hash="a" * 64,
            source_hash="b" * 64,
        )


def _worker(*, checkpoint_hash: str | None = "5" * 64) -> ShadowWorkerEvidence:
    return ShadowWorkerEvidence(
        account_complete=True,
        account_eligible=True,
        reconciliation_complete=True,
        reconciliation_clear=True,
        bootstrap_clear=True,
        cash_eligible=True,
        exposure_eligible=True,
        broker_policy_eligible=True,
        kill_switch_engaged=False,
        checkpoint_hash=checkpoint_hash,
    )


def _snapshot(*, observed_at: datetime = NOW - timedelta(seconds=1)) -> AlpacaActivationSnapshot:
    return AlpacaActivationSnapshot(
        symbol="XYZ",
        feed="iex",
        bid=Decimal("100.1"),
        ask=Decimal("100.2"),
        last_trade=Decimal("100.15"),
        quote_at=observed_at,
        trade_at=observed_at,
        quote_conditions=("R",),
        trade_conditions=("@",),
    )


def _interval_evidence(
    *,
    started_at: datetime,
    cutoff_at: datetime,
    market_coverage: str = "IEX",
) -> ShadowIntervalEvidence:
    snapshot = _snapshot(observed_at=cutoff_at)
    page_hashes = ("6" * 64, "7" * 64)
    event_hashes = ("8" * 64, "9" * 64)
    low_trade = Decimal("99.5")
    min_ask = Decimal("100.1")
    min_ask_at = cutoff_at - timedelta(seconds=1)
    evidence_hash = shadow_interval_evidence_hash(
        provider="ALPACA_MARKET_DATA",
        feed="iex",
        market_coverage=market_coverage,
        requested_start=started_at,
        requested_end=cutoff_at,
        page_hashes=page_hashes,
        event_hashes=event_hashes,
        event_count=2,
        low_trade=low_trade,
        min_ask=min_ask,
        min_ask_at=min_ask_at,
    )
    return ShadowIntervalEvidence(
        snapshot=snapshot,
        cutoff_at=cutoff_at,
        started_at=started_at,
        low_trade=low_trade,
        min_ask=min_ask,
        min_ask_at=min_ask_at,
        provider="ALPACA_MARKET_DATA",
        feed="iex",
        market_coverage=market_coverage,
        page_hashes=page_hashes,
        event_hashes=event_hashes,
        event_count=2,
        evidence_hash=evidence_hash,
    )


def test_shadow_observer_records_actual_gates_and_never_receives_a_broker() -> None:
    plan = _plan()
    repository = _Repository((plan,))
    quotes = _Quotes(_snapshot())
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(
            ShadowPlanCycleContext(
                market_session=NOW.date(),
                regular_window_started_at=NOW - timedelta(minutes=30),
                regular_window_ended_at=NOW + timedelta(hours=6),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )
        ),
        quotes=quotes,
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "COMPLETE"
    assert result.observed == 1
    assert quotes.calls == 1
    assert len(repository.facts) == 1
    facts = repository.facts[0]
    assert facts.checkpoint_hash == "5" * 64
    assert facts.gates.paper_order_submission_enabled is False
    assert facts.gates.live_execution_enabled is False
    assert facts.gates.reconciliation_clean is True


def test_shadow_observer_off_session_performs_zero_quote_reads_and_writes() -> None:
    repository = _Repository((_plan(),))
    quotes = _Quotes(_snapshot())
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(None),
        quotes=quotes,
        clock=lambda: NOW,
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "IDLE"
    assert result.observed == 0
    assert quotes.calls == 0
    assert repository.facts == []


def test_shadow_observer_missing_checkpoint_fails_closed_without_evidence() -> None:
    repository = _Repository((_plan(),))
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(
            ShadowPlanCycleContext(
                market_session=NOW.date(),
                regular_window_started_at=NOW - timedelta(minutes=30),
                regular_window_ended_at=NOW + timedelta(hours=6),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )
        ),
        quotes=_Quotes(_snapshot()),
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker(checkpoint_hash=None))

    assert result.status == "FAILED_CLOSED"
    assert result.observed == 0
    assert repository.facts == []


def test_shadow_observer_rejects_future_provider_fact() -> None:
    repository = _Repository((_plan(),))
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(
            ShadowPlanCycleContext(
                market_session=NOW.date(),
                regular_window_started_at=NOW - timedelta(minutes=30),
                regular_window_ended_at=NOW + timedelta(hours=6),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )
        ),
        quotes=_Quotes(_snapshot(observed_at=NOW + timedelta(seconds=3))),
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "FAILED_CLOSED"
    assert result.observed == 0
    assert repository.facts == []


def test_shadow_observer_binds_exact_post_decision_interval_cursor() -> None:
    last_cutoff = NOW - timedelta(minutes=5)
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.ENTRY_PENDING,
        last_sequence=1,
        last_observation_hash="a" * 64,
        last_received_at=last_cutoff,
        last_evidence_cutoff_at=last_cutoff,
        last_provider_trade_at=last_cutoff,
        entry_decided_at=last_cutoff,
        source_observation_hashes=("a" * 64,),
    )
    repository = _Repository((_plan(),), lifecycle=lifecycle)
    intervals = _Intervals(
        _interval_evidence(
            started_at=last_cutoff,
            cutoff_at=NOW - timedelta(seconds=1),
        )
    )
    quotes = _Quotes(_snapshot())
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(
            ShadowPlanCycleContext(
                market_session=NOW.date(),
                regular_window_started_at=NOW - timedelta(minutes=30),
                regular_window_ended_at=NOW + timedelta(hours=6),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )
        ),
        quotes=quotes,
        intervals=intervals,
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "COMPLETE"
    assert result.observed == 1
    assert quotes.calls == 0
    assert intervals.calls == 1
    facts = repository.facts[0]
    assert facts.evidence_cutoff_at == NOW - timedelta(seconds=1)
    assert facts.received_at == NOW + timedelta(seconds=2)
    assert facts.interval_started_at == last_cutoff
    assert facts.interval_ended_at == NOW - timedelta(seconds=1)
    assert facts.interval_market_coverage == "IEX"
    assert facts.interval_event_count == 2


def test_shadow_observer_resolves_event_gate_at_delayed_evidence_cutoff() -> None:
    last_cutoff = NOW - timedelta(minutes=5)
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.ENTRY_PENDING,
        last_sequence=1,
        last_observation_hash="a" * 64,
        last_received_at=last_cutoff,
        last_evidence_cutoff_at=last_cutoff,
        last_provider_trade_at=last_cutoff,
        entry_decided_at=last_cutoff,
        source_observation_hashes=("a" * 64,),
    )
    repository = _Repository((_plan(),), lifecycle=lifecycle)
    contexts = _TimestampContexts(event_deadline=NOW - timedelta(milliseconds=500))
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=contexts,
        quotes=_Quotes(_snapshot()),
        intervals=_Intervals(
            _interval_evidence(
                started_at=last_cutoff,
                cutoff_at=NOW - timedelta(seconds=1),
            )
        ),
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "COMPLETE"
    assert contexts.calls == [NOW, NOW - timedelta(seconds=1)]
    assert repository.facts[0].mandatory_event_exit_due is False
    assert repository.facts[0].gates.event_eligible is True


def test_shadow_observer_never_advances_pending_entry_without_interval_source() -> None:
    last_cutoff = NOW - timedelta(minutes=5)
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.ENTRY_PENDING,
        last_sequence=1,
        last_observation_hash="a" * 64,
        last_received_at=last_cutoff,
        last_evidence_cutoff_at=last_cutoff,
        last_provider_trade_at=last_cutoff,
        entry_decided_at=last_cutoff,
        source_observation_hashes=("a" * 64,),
    )
    repository = _Repository((_plan(),), lifecycle=lifecycle)
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(
            ShadowPlanCycleContext(
                market_session=NOW.date(),
                regular_window_started_at=NOW - timedelta(minutes=30),
                regular_window_ended_at=NOW + timedelta(hours=6),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )
        ),
        quotes=_Quotes(_snapshot()),
        clock=lambda: NOW + timedelta(seconds=2),
    )

    result = runner.run(now=NOW, worker=_worker())

    assert result.status == "FAILED_CLOSED"
    assert result.observed == 0
    assert repository.facts == []


def test_provider_and_runner_capture_nonminute_then_restart_drains_frozen_cutoff() -> None:
    capture_now = NOW + timedelta(seconds=30, microseconds=123456)
    previous_cutoff = NOW - timedelta(minutes=5)
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.OPEN,
        last_sequence=1,
        last_observation_hash="a" * 64,
        last_received_at=previous_cutoff,
        last_evidence_cutoff_at=previous_cutoff,
        last_provider_trade_at=previous_cutoff,
        entry_decided_at=previous_cutoff,
        entry_at=previous_cutoff,
        entry_price=Decimal("100"),
        quantity=10,
        remaining_quantity=10,
        synthetic_position_quantity=10,
        confirmed_stop=Decimal("95"),
        source_observation_hashes=("a" * 64,),
    )
    repository = _Repository((_plan(),), lifecycle=lifecycle, close_on_finalize=True)
    context = ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )
    alpaca = _HistoricalAlpaca()
    massive = _HistoricalMassive()
    intervals = ProviderShadowIntervalSource(  # type: ignore[arg-type]
        alpaca=alpaca,
        massive=massive,
    )
    first = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(context),
        quotes=_Quotes(_snapshot()),
        intervals=intervals,
        clock=lambda: capture_now + timedelta(seconds=2),
    ).run(now=capture_now, worker=_worker())

    assert first.status == "COMPLETE"
    assert first.observed == 1
    assert alpaca.trade_calls == [(previous_cutoff, NOW)]
    assert alpaca.quote_calls == [(previous_cutoff, NOW)]
    assert massive.calls == []
    assert repository.facts == []
    assert len(repository.pending_cycles) == 1
    raw = repository.pending_cycles[0].facts
    assert raw.evidence_cutoff_at == NOW
    assert raw.received_at == capture_now + timedelta(seconds=2)
    assert raw.interval_complete is False
    assert raw.activation.last_trade_at == NOW - timedelta(seconds=1)
    assert raw.checkpoint_hash == "5" * 64

    restarted_alpaca = _HistoricalAlpaca()
    restarted_massive = _HistoricalMassive()
    restarted = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(replace(context, event_eligible=False, mandatory_event_exit_due=True)),
        quotes=_Quotes(_snapshot(observed_at=NOW + timedelta(minutes=16))),
        intervals=ProviderShadowIntervalSource(  # type: ignore[arg-type]
            alpaca=restarted_alpaca,
            massive=restarted_massive,
        ),
        clock=lambda: NOW + timedelta(minutes=17),
    ).run(now=NOW + timedelta(minutes=17), worker=_worker(checkpoint_hash="f" * 64))

    assert restarted.status == "COMPLETE"
    assert restarted.observed == 1
    assert repository.pending_cycles == []
    assert len(repository.facts) == 1
    settled = repository.facts[0]
    assert settled.evidence_cutoff_at == NOW
    assert settled.interval_ended_at == NOW
    assert settled.received_at == NOW + timedelta(minutes=17)
    assert settled.interval_market_coverage == "CONSOLIDATED_MINUTE"
    assert settled.interval_low_trade == Decimal("94")
    assert settled.checkpoint_hash == "5" * 64
    assert settled.gates.event_eligible is True
    assert settled.mandatory_event_exit_due is False
    assert restarted_alpaca.trade_calls == [(previous_cutoff, NOW)]
    assert restarted_alpaca.quote_calls == [(previous_cutoff, NOW)]
    assert restarted_massive.calls == [(previous_cutoff, NOW - timedelta(milliseconds=1))]


def test_missing_consolidated_minute_keeps_one_pending_and_never_completes() -> None:
    previous_cutoff = NOW - timedelta(minutes=5)
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.OPEN,
        last_evidence_cutoff_at=previous_cutoff,
        last_provider_trade_at=previous_cutoff,
        entry_decided_at=previous_cutoff,
        entry_at=previous_cutoff,
        entry_price=Decimal("100"),
        quantity=10,
        remaining_quantity=10,
        synthetic_position_quantity=10,
        confirmed_stop=Decimal("95"),
    )
    repository = _Repository((_plan(),), lifecycle=lifecycle)
    context = ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )
    realtime = _interval_evidence(
        started_at=previous_cutoff,
        cutoff_at=NOW,
    )
    ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(context),
        quotes=_Quotes(_snapshot()),
        intervals=_Intervals(None, realtime=realtime),
        clock=lambda: NOW + timedelta(seconds=2),
    ).run(now=NOW, worker=_worker())

    result = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(context),
        quotes=_Quotes(_snapshot()),
        intervals=_Intervals(None, realtime=realtime),
        clock=lambda: NOW + timedelta(minutes=17),
    ).run(now=NOW + timedelta(minutes=17), worker=_worker())

    assert result.status == "FAILED_CLOSED"
    assert result.observed == 0
    assert len(repository.pending_cycles) == 1
    assert repository.facts == []


def test_shadow_governance_runs_expiry_without_any_execution_adapter() -> None:
    repository = _Repository((_plan(),), expired_plans=2)

    result = ShadowGovernanceRunner(repository).run(now=NOW)

    assert result.status == "COMPLETE"
    assert result.nominated is False
    assert result.expired_plans == 2
    assert result.assessed is False


class _ShortCalendarRepository(_Repository):
    def next_nomination(self, *, now: datetime) -> None:
        del now
        raise ShadowNominationDeferred(
            CALENDAR_COVERAGE_INSUFFICIENT,
            "Future Shadow planning/maturation calendar is incomplete.",
        )

    def nominate_program(self, nomination: object) -> FrozenShadowProgram | None:
        raise AssertionError("A skipped nomination must never freeze a program.")


def test_ps_071_short_future_calendar_skips_nomination_but_keeps_governance() -> None:
    repository = _ShortCalendarRepository((_plan(),), expired_plans=1)

    result = ShadowGovernanceRunner(repository, legacy_nomination=True).run(now=NOW)

    assert result.status == "COMPLETE"
    assert result.nominated is False
    assert result.expired_plans == 1
    assert result.nomination_skipped_reason == CALENDAR_COVERAGE_INSUFFICIENT
    idle = ShadowGovernanceRunner(
        _ShortCalendarRepository(()), legacy_nomination=True
    ).run(now=NOW)
    assert idle.status == "IDLE"
    assert idle.nomination_skipped_reason == CALENDAR_COVERAGE_INSUFFICIENT


def test_ps_071_repository_raises_retryable_deferral_for_short_future_calendar() -> None:
    def nomination_row(count: int) -> dict[str, object]:
        return {
            "hypothesis": {"parameters": {}},
            "calendar_sessions": [
                {"session_date": (date(2026, 10, 2) + timedelta(days=day)).isoformat()}
                for day in range(count)
            ],
        }

    class _Session:
        def __init__(self, row: dict[str, object]) -> None:
            self.row = row

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, *_: object, **__: object) -> _Session:
            return self

        def mappings(self) -> _Session:
            return self

        def one_or_none(self) -> dict[str, object]:
            return self.row

    for count in (0, 6, 24):
        repository = PostgresShadowChallengerRepository(
            lambda count=count: _Session(nomination_row(count))  # type: ignore[arg-type,misc]
        )
        try:
            repository.next_nomination(now=NOW)
        except ShadowNominationDeferred as deferred:
            assert deferred.reason_code == CALENDAR_COVERAGE_INSUFFICIENT
        else:
            raise AssertionError("A short future calendar must defer nomination.")


def test_interval_source_uses_iex_only_for_post_decision_entry_marketability() -> None:
    last_cutoff = NOW - timedelta(minutes=5)
    cursor = ShadowCycleCursor(
        plan=_plan(),
        lifecycle=ShadowLifecycle(
            state=ShadowPlanState.ENTRY_PENDING,
            last_evidence_cutoff_at=last_cutoff,
            last_provider_trade_at=last_cutoff,
            entry_decided_at=last_cutoff,
        ),
    )
    alpaca = _HistoricalAlpaca()
    massive = _HistoricalMassive()
    source = ProviderShadowIntervalSource(  # type: ignore[arg-type]
        alpaca=alpaca,
        massive=massive,
    )
    context = ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )

    evidence = source.interval_evidence(
        cursor=cursor,
        context=context,
        observed_until=NOW,
    )

    assert evidence is not None
    assert evidence.market_coverage == "IEX"
    assert evidence.started_at == last_cutoff
    assert evidence.cutoff_at == NOW
    assert evidence.event_count == 2
    assert len(evidence.event_hashes) == 2
    assert massive.calls == []


def test_open_interval_requires_every_consolidated_minute_and_uses_worst_low() -> None:
    last_cutoff = NOW - timedelta(minutes=20)
    cursor = ShadowCycleCursor(
        plan=_plan(),
        lifecycle=ShadowLifecycle(
            state=ShadowPlanState.OPEN,
            last_evidence_cutoff_at=last_cutoff,
            last_provider_trade_at=last_cutoff,
            entry_at=last_cutoff,
            entry_price=Decimal("102"),
            quantity=10,
            remaining_quantity=10,
            synthetic_position_quantity=10,
            confirmed_stop=Decimal("95"),
        ),
    )
    context = ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )
    alpaca = _HistoricalAlpaca()
    complete = ProviderShadowIntervalSource(  # type: ignore[arg-type]
        alpaca=alpaca,
        massive=_HistoricalMassive(),
    ).interval_evidence(cursor=cursor, context=context, observed_until=NOW)
    incomplete = ProviderShadowIntervalSource(  # type: ignore[arg-type]
        alpaca=_HistoricalAlpaca(),
        massive=_HistoricalMassive(omit_last=True),
    ).interval_evidence(cursor=cursor, context=context, observed_until=NOW)

    assert complete is not None
    assert complete.market_coverage == "CONSOLIDATED_MINUTE"
    assert complete.cutoff_at == NOW - timedelta(minutes=16)
    assert complete.low_trade == Decimal("94")
    assert complete.event_count == 6
    assert len(complete.event_hashes) == 3
    assert incomplete is None


def test_open_realtime_capture_uses_last_completed_minute_at_nonminute_poll() -> None:
    last_cutoff = NOW - timedelta(minutes=5)
    cursor = ShadowCycleCursor(
        plan=_plan(),
        lifecycle=ShadowLifecycle(
            state=ShadowPlanState.OPEN,
            last_evidence_cutoff_at=last_cutoff,
            last_provider_trade_at=last_cutoff,
            entry_at=last_cutoff,
            entry_price=Decimal("102"),
            quantity=10,
            remaining_quantity=10,
            synthetic_position_quantity=10,
            confirmed_stop=Decimal("95"),
        ),
    )
    context = ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )
    alpaca = _HistoricalAlpaca()
    massive = _HistoricalMassive()

    evidence = ProviderShadowIntervalSource(  # type: ignore[arg-type]
        alpaca=alpaca,
        massive=massive,
    ).realtime_evidence(
        cursor=cursor,
        context=context,
        observed_until=NOW + timedelta(seconds=30, microseconds=123456),
    )

    assert evidence is not None
    assert evidence.cutoff_at == NOW
    assert evidence.snapshot.quote_at < NOW
    assert evidence.snapshot.trade_at < NOW
    assert evidence.market_coverage == "IEX"
    assert alpaca.trade_calls == [(last_cutoff, NOW)]
    assert alpaca.quote_calls == [(last_cutoff, NOW)]
    assert massive.calls == []


class _ShadowCalendar:
    def calendar(self, start: date, end: date) -> list[dict[str, str]]:
        del start, end
        return [
            {"date": value.isoformat(), "open": "09:30", "close": "16:00"}
            for value in (
                date(2026, 9, 8),
                date(2026, 9, 9),
                date(2026, 9, 10),
                date(2026, 9, 11),
                date(2026, 9, 14),
            )
        ]


class _ShadowEvents:
    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile:
        del as_of
        return MassiveTickerProfile(
            symbol=symbol,
            ticker_type=MassiveTickerType.ETF,
            active=True,
            market="stocks",
            locale="us",
            currency="USD",
        )

    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[AlphaVantageEarningsEvent, ...]:
        del symbol, start, end
        return ()


def test_shadow_context_uses_authoritative_session_and_post_close_settlement() -> None:
    source = ProviderShadowPlanContextSource(
        calendar=_ShadowCalendar(),
        profiles=_ShadowEvents(),
        earnings=_ShadowEvents(),
    )

    regular = source.context_for_plan(plan=_plan(), now=NOW)
    post_close = source.context_for_plan(plan=_plan(), now=datetime(2026, 9, 8, 20, 20, tzinfo=UTC))

    assert regular is not None
    assert regular.market_session == date(2026, 9, 8)
    assert regular.regular_window_started_at == datetime(2026, 9, 8, 13, 30, tzinfo=UTC)
    assert regular.regular_window_ended_at == datetime(2026, 9, 8, 20, 0, tzinfo=UTC)
    assert regular.event_snapshot_source_at == NOW
    assert regular.event_snapshot_hash is not None
    assert post_close is not None
    assert post_close.market_session == date(2026, 9, 8)
    assert post_close.event_snapshot_source_at == datetime(2026, 9, 8, 20, 0, tzinfo=UTC)
    assert post_close.event_snapshot_hash is not None


def test_shadow_context_writes_nothing_on_holiday_or_after_settlement() -> None:
    source = ProviderShadowPlanContextSource(
        calendar=_ShadowCalendar(),
        profiles=_ShadowEvents(),
        earnings=_ShadowEvents(),
    )

    assert (
        source.context_for_plan(plan=_plan(), now=datetime(2026, 9, 7, 14, 0, tzinfo=UTC)) is None
    )
    assert (
        source.context_for_plan(plan=_plan(), now=datetime(2026, 9, 8, 20, 31, tzinfo=UTC)) is None
    )


class _PlanningReached(Exception):
    pass


class _HoldoutPlanningRepository:
    def __init__(self, program: FrozenShadowProgram) -> None:
        self.program = program

    def active_program(self) -> FrozenShadowProgram:
        return self.program

    def planning_programs(self) -> tuple[FrozenShadowProgram, ...]:
        return (self.program,)

    def completed_planning_pair(self, **values: object) -> None:
        raise _PlanningReached

    def planning_commitments(self, **values: object) -> None:
        raise AssertionError("A pre-holdout session must never read a cohort ledger.")

    def persist_planning_pair(self, **values: object) -> None:
        raise AssertionError("A pre-holdout session must never persist Shadow evidence.")


def _close_plan_inputs(program: FrozenShadowProgram) -> ShadowClosePlanInputs:
    days = _champion_sessions()
    return ShadowClosePlanInputs(
        source=_ChampionFakeSource({}),
        base_release=replace(
            BASELINE_RELEASE,
            strategy_id=program.strategy_id,
            version=program.base_strategy_version,
            parameter_hash=program.base_parameter_hash,
        ),
        symbols=("XYZ",),
        universe_version="test",
        universe_buckets={"XYZ": "core_technology"},
        universe_release_hash=program.universe_release_hash,
        source_evaluations={
            "XYZ": ShadowSourceEvaluation(
                evaluation_id=uuid.uuid4(), instrument_id=uuid.uuid4(), decision_hash="a" * 64
            )
        },
        history_sessions=days[:252],
        activation_sessions=(days[252], days[253]),
        portfolio=PortfolioSnapshot(Decimal(1), Decimal(0)),
        now=days[251].close_at + timedelta(minutes=20),
    )


def test_ps_072_program_frozen_after_signal_close_skips_pre_holdout_session() -> None:
    """Production 2026-10-02: the first program froze at 00:17 UTC, after the
    2026-10-01 close, so its holdout starts on 2026-10-02. The planner's cut was
    still 2026-10-01 and the Shadow planner built plans for it, which the
    ShadowPlan holdout invariant rejected with ValueError. That session is
    pre-holdout: Shadow is IDLE and reads or writes nothing."""
    days = _champion_sessions()
    signal, activation = days[251], days[252]
    program = replace(
        _plan().program,
        holdout_started_on=activation.session_date,
        holdout_planning_ends_on=activation.session_date + timedelta(days=20),
        frozen_at=signal.close_at + timedelta(hours=4, minutes=17),
    )
    inputs = _close_plan_inputs(program)

    result = ShadowClosePlanner(_HoldoutPlanningRepository(program)).run(inputs)

    assert result == ShadowClosePlanResult(status="IDLE")
    # The first holdout session itself is still planned.
    first_session = replace(
        program,
        holdout_started_on=signal.session_date,
        frozen_at=signal.open_at - timedelta(hours=1),
    )
    with pytest.raises(_PlanningReached):
        ShadowClosePlanner(_HoldoutPlanningRepository(first_session)).run(inputs)


def test_ps_075_catch_up_planning_rebuilds_the_cut_lazily_and_closes_it() -> None:
    """A completed or pre-holdout session never opens the durable cut; any other
    session reads bars only from it (no provider client exists on this path)."""
    from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError
    from swing_trading_assistant.strategy.shadow_runtime import (
        PostgresShadowCloseCoordinator,
        PublishedChampionCutSource,
    )

    days = _champion_sessions()
    program = replace(
        _plan().program,
        holdout_started_on=days[252].session_date,
        holdout_planning_ends_on=days[252].session_date + timedelta(days=20),
        frozen_at=days[251].close_at + timedelta(hours=4, minutes=17),
    )
    inputs = _close_plan_inputs(program)
    opened: list[object] = []

    class _Sources:
        def read(self, **values: object) -> dict[str, ShadowSourceEvaluation]:
            return dict(inputs.source_evaluations)

    def factory() -> object:
        opened.append(object())
        raise AssertionError("A pre-holdout session must not open the published cut.")

    coordinator = PostgresShadowCloseCoordinator(
        repository=_HoldoutPlanningRepository(program),  # type: ignore[arg-type]
        sources=_Sources(),  # type: ignore[arg-type]
        factory=factory,  # type: ignore[arg-type]
    )
    values = {
        "base_release": inputs.base_release, "symbols": inputs.symbols,
        "universe_version": inputs.universe_version,
        "universe_buckets": inputs.universe_buckets,
        "universe_release_hash": inputs.universe_release_hash,
        "history_sessions": inputs.history_sessions,
        "activation_sessions": inputs.activation_sessions, "now": inputs.now,
    }
    assert coordinator.run_from_published_cut(**values) == ShadowClosePlanResult(status="IDLE")
    assert opened == []
    with pytest.raises(RuntimeError, match="session factory"):
        PostgresShadowCloseCoordinator(
            repository=_HoldoutPlanningRepository(program),  # type: ignore[arg-type]
            sources=_Sources(),  # type: ignore[arg-type]
        ).run_from_published_cut(**values)
    cut = PublishedChampionCutSource(
        factory=factory,  # type: ignore[arg-type]
        release=inputs.base_release, symbols=inputs.symbols,
        history_sessions=inputs.history_sessions,
    )
    with pytest.raises(ShadowEvidenceError, match="outside"):
        cut.daily_bars_response("XYZ", days[0].session_date, days[250].session_date)
    assert opened == []
    cut.close()
