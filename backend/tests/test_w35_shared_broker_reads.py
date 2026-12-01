"""W-35 Part A: one positions + clock read per exit-supervision cycle, never a longer window.

The shared read's own start opens each plan's collection window, so a later plan
sees it as older and fails closed (or reads again) exactly like a slow per-plan read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_paper_exit_observation import NOW, Broker, Events, Market, _plan, _source

import swing_trading_assistant.paper_exit_observation as observation_module
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import PaperExitTransition, new_paper_exit
from swing_trading_assistant.exit_capabilities import BrokerProtectionFacts
from swing_trading_assistant.paper_exit_observation import (
    SHARED_BROKER_READ_REUSE_MAX_SECONDS,
    ExitCycleBrokerReads,
)
from swing_trading_assistant.worker import (
    PaperExitClosedSessionFacts,
    PaperExitCycleFacts,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    _run_exit_supervision,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    ExitApplicationStatus,
    PaperExitApplicationResult,
)

CLOSED_AT = datetime(2026, 9, 2, 20, 0, tzinfo=UTC)
EXECUTABLE = {"PaperExitCycleFacts", "PaperExitMarketEvidenceFacts"}


class CountingBroker(Broker):
    def __init__(self, plan, *, is_open: bool = True, timestamp=None) -> None:  # type: ignore[no-untyped-def]
        super().__init__(plan)
        self.clock_calls = 0
        self.is_open = is_open
        self.clock_timestamp = timestamp
        self.fail_positions = False
        self.fail_orders_on: set[int] = set()

    def list_orders(self, **values):  # type: ignore[no-untyped-def]
        if self.order_calls + 1 in self.fail_orders_on:
            self.order_calls += 1
            raise RuntimeError("orders unavailable")
        return super().list_orders(**values)

    def list_positions(self):  # type: ignore[no-untyped-def]
        self.position_calls += 1
        if self.fail_positions:
            raise RuntimeError("positions unavailable")
        return self.positions

    def clock(self):  # type: ignore[no-untyped-def]
        self.clock_calls += 1
        if self.is_open:
            values: dict[str, object] = {"is_open": True}
            if self.clock_timestamp is not None:
                values["timestamp"] = self.clock_timestamp.isoformat()
            return values
        return {
            "is_open": False, "timestamp": self.clock_timestamp.isoformat(),
            "next_open": "2026-09-03T13:30:00Z",
        }


class Time:
    """Controlled wall and monotonic clocks advancing together."""

    def __init__(self, start: datetime) -> None:
        self.wall = start
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds


def _timed(monkeypatch: pytest.MonkeyPatch, start: datetime) -> Time:
    time = Time(start)
    monkeypatch.setattr(observation_module, "monotonic", lambda: time.mono)
    return time


# --- call counting ------------------------------------------------------------------


@pytest.mark.parametrize("plans", [1, 16, 40])
def test_positions_and_clock_read_once_per_cycle_orders_per_plan(plans: int) -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    source = _source(broker, Market(), Events())
    cycle = source.begin_exit_cycle()
    for _ in range(plans):
        facts = source.facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=NOW, cycle_reads=cycle,
        )
        assert facts is not None
    assert broker.position_calls == 1
    assert broker.clock_calls == 1
    assert broker.order_calls == plans
    assert cycle.reads == 1


@pytest.mark.parametrize("plans", [1, 16, 40])
def test_worker_cycle_owns_one_shared_read_for_all_plans(plans: int) -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    source = _source(broker, Market(), Events())
    exit = new_paper_exit(plan)
    work = tuple(PaperExitRecoveryWork(plan, exit, PaperExitTransition(exit))
                 for _ in range(plans))
    application = StableApplication()
    result = _run_exit_supervision(
        recovery=Recovery(work), observations=source, application=application,
        settings=_settings(), now=NOW, clock=lambda: NOW,
    )
    assert result.recovered_exits == plans
    assert application.applied == plans
    assert broker.position_calls == 1
    assert broker.clock_calls == 1
    assert broker.order_calls == plans
    # The next cycle never reuses the previous cycle's read.
    _run_exit_supervision(
        recovery=Recovery(work), observations=source, application=StableApplication(),
        settings=_settings(), now=NOW, clock=lambda: NOW,
    )
    assert broker.position_calls == broker.clock_calls == 2


def test_documented_rereads_when_plans_take_longer_than_the_reuse_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    broker = CountingBroker(plan)
    source = _source(broker, Market(), Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    now = time.wall
    for _ in range(10):
        source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=now, cycle_reads=cycle)
        time.advance(0.75)
    # 0.75 s per plan and a 2 s reuse limit: a new read every third plan.
    assert SHARED_BROKER_READ_REUSE_MAX_SECONDS == 2.0
    assert broker.position_calls == broker.clock_calls == cycle.reads == 4
    assert broker.order_calls == 10


# --- freshness ----------------------------------------------------------------------


def test_reused_read_starts_the_later_plans_window(monkeypatch: pytest.MonkeyPatch) -> None:
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    market = Market()
    broker = CountingBroker(plan, timestamp=NOW)
    source = _source(broker, market, Events(), clock=lambda: time.wall,
                     action_specific_evidence_enabled=True)
    _exit_market(market)
    cycle = source.begin_exit_cycle()
    first = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                  cycle_reads=cycle)
    shared_start = time.wall
    time.advance(1.5)
    market.snapshot = replace(market.snapshot, quote_at=time.wall, trade_at=time.wall)
    second = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                   cycle_reads=cycle)
    assert broker.position_calls == 1
    assert first is not None and second is not None
    # The later plan's collection start is the shared read's start, not its own.
    assert second.facts_started_at == shared_start
    assert second.broker_protection is not None
    assert second.broker_protection.collection_started_at == shared_start
    assert second.broker_protection.collection_seconds == pytest.approx(1.5)


@pytest.mark.parametrize("plan_work_seconds", [3.6, 4.0])
def test_reused_read_too_old_for_a_later_plan_fails_closed_like_a_slow_read(
    monkeypatch: pytest.MonkeyPatch, plan_work_seconds: float,
) -> None:
    """Shared read fresh for plan 1; plan 2 reuses it at 1.5 s, then needs 3.6+ s more."""
    shared = _second_plan_after(monkeypatch, reuse_age=1.5, work=plan_work_seconds)
    per_plan = _single_slow_plan(monkeypatch, work=1.5 + plan_work_seconds)
    assert shared == per_plan
    assert shared not in EXECUTABLE


def test_reused_read_within_budget_passes_as_a_per_plan_read_of_the_same_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _second_plan_after(monkeypatch, reuse_age=1.5, work=1.0)
    per_plan = _single_slow_plan(monkeypatch, work=2.5)
    assert shared == per_plan == "PaperExitMarketEvidenceFacts"


def test_even_an_over_lenient_reuse_limit_cannot_extend_a_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safety net: the window check, not the reuse limit, is what rejects an old read."""
    monkeypatch.setattr(observation_module, "SHARED_BROKER_READ_REUSE_MAX_SECONDS", 60.0)
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    market = Market()
    broker = CountingBroker(plan, timestamp=NOW)
    source = _source(broker, market, Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                 cycle_reads=cycle) is not None
    time.advance(6)
    market.snapshot = replace(market.snapshot, quote_at=time.wall, trade_at=time.wall)
    later = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                  cycle_reads=cycle)
    assert broker.position_calls == 1  # the old read was reused...
    assert not isinstance(later, PaperExitCycleFacts)  # ...and the plan failed closed.


def test_read_older_than_the_reuse_limit_is_read_again_and_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    market = Market()
    broker = CountingBroker(plan)
    source = _source(broker, market, Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW, cycle_reads=cycle)
    time.advance(SHARED_BROKER_READ_REUSE_MAX_SECONDS + 0.01)
    market.snapshot = replace(market.snapshot, quote_at=time.wall, trade_at=time.wall)
    later_start = time.wall
    later = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                  cycle_reads=cycle)
    assert broker.position_calls == broker.clock_calls == 2
    assert isinstance(later, PaperExitCycleFacts)
    assert later.facts_started_at == later_start


def test_read_started_before_the_plans_now_is_never_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The closed-session refresh asks with a later ``now``: it always reads anew."""
    time = _timed(monkeypatch, CLOSED_AT)
    plan = _plan()
    broker = CountingBroker(plan, is_open=False, timestamp=CLOSED_AT)
    source = _source(broker, Market(), Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    first = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=CLOSED_AT,
                                  cycle_reads=cycle)
    assert isinstance(first, PaperExitClosedSessionFacts)
    time.advance(0.5)
    broker.clock_timestamp = time.wall
    refreshed = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=time.wall,
                                      cycle_reads=cycle)
    assert broker.position_calls == broker.clock_calls == 2
    assert isinstance(refreshed, PaperExitClosedSessionFacts)
    assert refreshed.collection_started_at == time.wall


# --- closed session -----------------------------------------------------------------


def test_closed_session_reuse_counts_the_shared_clock_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    time = _timed(monkeypatch, CLOSED_AT)
    plan = _plan()
    broker = CountingBroker(plan, is_open=False, timestamp=CLOSED_AT)
    source = _source(broker, Market(), Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    first = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=CLOSED_AT,
                                  cycle_reads=cycle)
    time.advance(1.5)
    second = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=CLOSED_AT,
                                   cycle_reads=cycle)
    assert broker.position_calls == broker.clock_calls == 1
    assert isinstance(first, PaperExitClosedSessionFacts)
    assert isinstance(second, PaperExitClosedSessionFacts)
    assert second.collection_started_at == CLOSED_AT
    assert second.collection_started_monotonic == 1000.0
    assert second.clock_observed_at == CLOSED_AT
    # The proof expires 5 s after the SHARED read, not after the later plan's start.
    assert second.timing_is_current(now=CLOSED_AT + timedelta(seconds=4.9),
                                    monotonic_now=1004.9)
    assert not second.timing_is_current(now=CLOSED_AT + timedelta(seconds=5.1),
                                        monotonic_now=1005.1)


def test_closed_session_over_lenient_reuse_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(observation_module, "SHARED_BROKER_READ_REUSE_MAX_SECONDS", 60.0)
    time = _timed(monkeypatch, CLOSED_AT)
    plan = _plan()
    broker = CountingBroker(plan, is_open=False, timestamp=CLOSED_AT)
    source = _source(broker, Market(), Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=CLOSED_AT,
                          cycle_reads=cycle)
    time.advance(5.5)
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=CLOSED_AT,
                                 cycle_reads=cycle) is None
    assert broker.position_calls == 1


# --- errors -------------------------------------------------------------------------


@pytest.mark.parametrize("plans", [1, 16])
def test_broker_error_on_the_shared_read_fails_every_plan_closed(plans: int) -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    source = _source(broker, Market(), Events())
    good = source.begin_exit_cycle()
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                 cycle_reads=good) is not None
    broker.fail_positions = True
    cycle = source.begin_exit_cycle()  # next cycle: the earlier read is not reachable
    for _ in range(plans):
        assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                     cycle_reads=cycle) is None
    # A failed read is never stored: each plan tried its own read and failed closed.
    assert broker.position_calls == 1 + plans
    assert cycle.reads == plans


def test_one_plan_raising_does_not_poison_the_shared_read() -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    broker.fail_orders_on = {2}
    source = _source(broker, Market(), Events())
    cycle = source.begin_exit_cycle()
    results = [source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                     cycle_reads=cycle) for _ in range(3)]
    assert results[0] is not None and results[1] is None and results[2] is not None
    assert results[2] == results[0]
    assert broker.position_calls == broker.clock_calls == 1


def test_each_plan_gets_its_own_clock_copy() -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    cycle = _source(broker, Market(), Events()).begin_exit_cycle()
    read = cycle.read_for(now=NOW, collection_started_at=NOW, collection_started_monotonic=1.0)
    mine = ExitCycleBrokerReads.clock_for_plan(read)
    mine["is_open"] = False
    assert ExitCycleBrokerReads.clock_for_plan(read)["is_open"] is True
    assert isinstance(read.positions, tuple)


def test_cycle_reads_from_another_broker_are_refused() -> None:
    plan = _plan()
    source = _source(CountingBroker(plan), Market(), Events())
    other = _source(CountingBroker(plan), Market(), Events()).begin_exit_cycle()
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                 cycle_reads=other) is None


def test_equivalence_when_reads_return_the_same_data() -> None:
    plan = _plan()
    per_plan = [
        _source(CountingBroker(plan), Market(), Events()).facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=NOW)
        for _ in range(3)
    ]
    source = _source(CountingBroker(plan), Market(), Events())
    cycle = source.begin_exit_cycle()
    shared = [source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                    cycle_reads=cycle) for _ in range(3)]
    assert shared == per_plan


# --- after an exit command in the cycle ---------------------------------------------


def test_worker_invalidates_the_shared_read_after_a_broker_command() -> None:
    plan = _plan()
    broker = CountingBroker(plan)
    source = _source(broker, Market(), Events())
    exit = new_paper_exit(plan)
    work = tuple(PaperExitRecoveryWork(plan, exit, PaperExitTransition(exit))
                 for _ in range(4))
    application = StableApplication(broker_calls_on={2})
    _run_exit_supervision(
        recovery=Recovery(work), observations=source, application=application,
        settings=_settings(), now=NOW, clock=lambda: NOW,
    )
    # Plans 1-2 share the first read; plan 2 sent a command, so plans 3-4 read again.
    assert broker.position_calls == broker.clock_calls == 2
    assert broker.order_calls == 4


def test_source_without_cycle_support_keeps_the_old_call() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    seen: list[dict[str, object]] = []

    class Plain:
        def facts_for_exit(self, **values: object) -> None:
            seen.append(values)

    _run_exit_supervision(
        recovery=Recovery((PaperExitRecoveryWork(plan, exit, PaperExitTransition(exit)),)),
        observations=Plain(), application=StableApplication(),  # type: ignore[arg-type]
        settings=_settings(), now=NOW, clock=lambda: NOW,
    )
    assert seen == [{"plan": plan, "exit": exit, "now": NOW}]


# --- helpers ------------------------------------------------------------------------


def _settings() -> Settings:
    return Settings(
        app_env="paper",
        massive_api_key="test-massive",
        alpha_vantage_api_key="test-alpha",
        alpaca_paper_api_key="test-alpaca",
        alpaca_paper_api_secret="test-secret",
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
    )


class Recovery:
    def __init__(self, work: tuple[PaperExitRecoveryWork, ...]) -> None:
        self.work = work

    def recoverable_exit_work(self, *, now: datetime) -> PaperExitRecoveryBatch:
        return PaperExitRecoveryBatch(self.work)


class StableApplication:
    def __init__(self, broker_calls_on: set[int] | None = None) -> None:
        self.applied = 0
        self.broker_calls_on = broker_calls_on or set()

    def record_broker_observations(self, **_: object) -> tuple[str, ...]:
        return ()

    def apply(self, *, transition, **_: object) -> PaperExitApplicationResult:  # type: ignore[no-untyped-def]
        self.applied += 1
        calls = 1 if self.applied in self.broker_calls_on else 0
        return PaperExitApplicationResult(transition.exit, ExitApplicationStatus.APPLIED, (),
                                          calls)


def _exit_market(market: Market) -> None:
    from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

    def exit_snapshot(symbol: str) -> AlpacaExitSnapshot:
        s = market.snapshot
        return AlpacaExitSnapshot(symbol, "iex", s.bid, s.ask, s.last_trade, s.quote_at,
                                  s.trade_at, (), ())

    market.exit_snapshot = exit_snapshot  # type: ignore[attr-defined]


class SlowMarket(Market):
    """Market read that takes ``delay`` seconds and returns a quote fresh at receipt."""

    def __init__(self, time: Time, delay: float) -> None:
        super().__init__()
        self.time = time
        self.delay = delay

    def activation_snapshot(self, symbol: str):  # type: ignore[no-untyped-def]
        self.calls += 1
        self.time.advance(self.delay)
        return replace(self.snapshot, quote_at=self.time.wall, trade_at=self.time.wall)


def _second_plan_after(monkeypatch: pytest.MonkeyPatch, *, reuse_age: float, work: float):  # type: ignore[no-untyped-def]
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    market = SlowMarket(time, 0.0)
    broker = CountingBroker(plan, timestamp=NOW)
    source = _source(broker, market, Events(), clock=lambda: time.wall)
    cycle = source.begin_exit_cycle()
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                 cycle_reads=cycle) is not None
    time.advance(reuse_age)
    market.delay = work
    result = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW,
                                   cycle_reads=cycle)
    assert broker.position_calls == 1
    return _comparable(result)


def _single_slow_plan(monkeypatch: pytest.MonkeyPatch, *, work: float):  # type: ignore[no-untyped-def]
    time = _timed(monkeypatch, NOW)
    plan = _plan()
    market = SlowMarket(time, work)
    broker = CountingBroker(plan, timestamp=NOW)
    source = _source(broker, market, Events(), clock=lambda: time.wall)
    return _comparable(source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW))


def _comparable(result):  # type: ignore[no-untyped-def]
    """Type and blocking action; timestamps differ between the two set-ups by design."""
    if result is None or isinstance(result, BrokerProtectionFacts):
        return type(result).__name__
    if isinstance(result, PaperExitCycleFacts):
        return type(result).__name__
    return (type(result).__name__, getattr(result, "required_action", None))
