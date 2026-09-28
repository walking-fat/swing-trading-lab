from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import swing_trading_assistant.paper_exit_observation as observation_module
from swing_trading_assistant.brokers import (
    AlpacaPaperFill,
    AlpacaPaperOrder,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderSide,
    client_order_id_for,
)
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import PaperExitPhase, new_paper_exit
from swing_trading_assistant.paper_exit_observation import (
    PaperExitSlowFactsCache,
    PostgresEmergencyExitStateSource,
    PostgresPaperExitObservationSource,
    _complete_order_fill_history,
    _first_reduction_id,
)
from swing_trading_assistant.paper_worker_runtime import PostgresPaperRuntimeFactory
from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.providers import (
    AlphaVantageEarningsEvent,
    MassiveDailyBarsResponse,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.providers.alpaca_market_data import AlpacaActivationSnapshot
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.worker import PaperExitClosedSessionFacts

NOW = datetime(2026, 9, 2, 18, 0, tzinfo=UTC)


def _plan() -> PaperTradePlan:
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        portfolio="CHAMPION_PAPER",
        symbol="AAPL",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("10000"),
        settled_unreserved_cash=Decimal("1000"),
        risk_budget=Decimal("50"),
        notional_cap=Decimal("1000"),
        sizing_risk_per_share=Decimal("6"),
        quantity=4,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("94"),
        pullback_low=Decimal("95"),
        planned_risk=Decimal("24"),
        maximum_notional=Decimal("400"),
        valid_from=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
        expires_at=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        exit_lifecycle=ExitLifecycle(
            initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
            initial_stop="94",
            pullback_low="95",
            first_target_r_multiple="1.50",
            first_reduction_fraction="0.50_FLOOR",
            runner_floor="ACTUAL_ENTRY",
            runner_trailing_atr_multiple="2.00",
            fixed_atr14="2.00",
            time_exit_holding_day=10,
            after_hours_disabled=True,
        ),
        setup_key="champion:exit:observation",
        decision_hash="c" * 64,
    )


def _order(
    *,
    broker_id: str,
    client_id: str,
    side: PaperOrderSide,
    quantity: str,
    filled: str,
    order_type: str,
    time_in_force: str,
    status: str,
    limit: str | None = None,
    stop: str | None = None,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=broker_id,
        client_order_id=client_id,
        symbol="AAPL",
        quantity=Decimal(quantity),
        filled_quantity=Decimal(filled),
        side=side,
        order_type=order_type,
        time_in_force=time_in_force,
        status=status,
        limit_price=Decimal(limit) if limit is not None else None,
        stop_price=Decimal(stop) if stop is not None else None,
        submitted_at=NOW.isoformat(),
        filled_at=NOW.isoformat() if filled != "0" else None,
        canceled_at=None,
    )


def _fill(
    *,
    broker_id: str,
    activity_id: str,
    side: PaperOrderSide,
    quantity: str,
    cumulative: str | None = None,
    leaves: str = "0",
    order_status: str = "filled",
) -> AlpacaPaperFill:
    value = Decimal(quantity)
    return AlpacaPaperFill(
        activity_id=activity_id,
        broker_order_id=broker_id,
        symbol="AAPL",
        side=side,
        quantity=value,
        price=Decimal("100") if side is PaperOrderSide.BUY else Decimal("106"),
        cumulative_quantity=Decimal(cumulative) if cumulative is not None else value,
        leaves_quantity=Decimal(leaves),
        transaction_at=datetime(2026, 9, 1, 14, 0, tzinfo=UTC),
        order_status=order_status,
    )


class Emergency:
    def __init__(self, value: bool | None = False) -> None:
        self.value = value

    def emergency_exit_required(self, **_: object) -> bool | None:
        return self.value


class _RowsResult:
    def __init__(self, rows: tuple[dict[str, object], ...]) -> None:
        self._rows = rows

    def mappings(self) -> _RowsResult:
        return self

    def all(self) -> tuple[dict[str, object], ...]:
        return self._rows


class _EmergencySession:
    def __init__(self, rows: tuple[dict[str, object], ...]) -> None:
        self._rows = rows

    def __enter__(self) -> _EmergencySession:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, statement: object) -> _RowsResult:
        if "SELECT event_version" in str(statement):
            return _RowsResult(self._rows)
        return _RowsResult(())


class _EmergencyFactory:
    def __init__(self, rows: tuple[dict[str, object], ...]) -> None:
        self._rows = rows
        self.kw: dict[str, object] = {}

    def begin(self) -> _EmergencySession:
        return _EmergencySession(self._rows)


def _breaker_row(
    version: int,
    state: str,
    *,
    occurred_at: datetime = datetime(2025, 1, 1, tzinfo=UTC),
) -> dict[str, object]:
    required = state in {"OPEN", "HALF_OPEN"}
    evidence = {"emergency_exit_required": required}
    reason = f"TEST_{state}"
    return {
        "event_version": version,
        "state": state,
        "reason_code": reason,
        "event_hash": canonical_hash(
            {
                "scope_type": "PORTFOLIO",
                "scope_key": "CHAMPION_PAPER",
                "breaker_type": "EMERGENCY_EXIT",
                "state": state,
                "reason_code": reason,
                "evidence": evidence,
            }
        ),
        "evidence": evidence,
        "occurred_at": occurred_at,
    }


class Broker:
    def __init__(self, plan: PaperTradePlan) -> None:
        self.closed = False
        self.calendar_calls = 0
        self.order_calls = 0
        self.fill_calls = 0
        self.fill_requests: list[tuple[str | None, str | None]] = []
        self.position_calls = 0
        self.orders = (
            _order(
                broker_id="entry-order",
                client_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
                side=PaperOrderSide.BUY,
                quantity="4",
                filled="4",
                order_type="limit",
                time_in_force="day",
                status="filled",
                limit="100",
            ),
            _order(
                broker_id="protective-order",
                client_id=client_order_id_for("protect:entry:4"),
                side=PaperOrderSide.SELL,
                quantity="4",
                filled="0",
                order_type="stop",
                time_in_force="gtc",
                status="new",
                stop="94",
            ),
        )
        self.fills = (
            _fill(
                broker_id="entry-order",
                activity_id="entry-fill",
                side=PaperOrderSide.BUY,
                quantity="4",
            ),
        )
        self.positions = (
            AlpacaPaperPosition(
                asset_id="asset-aapl",
                symbol="AAPL",
                quantity=Decimal("4"),
                available_quantity=Decimal("0"),
                side=AlpacaPositionSide.LONG,
                average_entry_price=Decimal("100"),
                current_price=Decimal("105"),
                market_value=Decimal("420"),
            ),
        )

    def list_orders(self, **_: object) -> tuple[AlpacaPaperOrder, ...]:
        self.order_calls += 1
        return self.orders

    def list_fill_activities(
        self,
        *,
        broker_order_id: str | None = None,
        page_size: int = 100,
        direction: str = "desc",
        page_token: str | None = None,
    ) -> tuple[AlpacaPaperFill, ...]:
        self.fill_calls += 1
        assert direction == "asc"
        self.fill_requests.append((broker_order_id, page_token))
        rows = tuple(
            fill
            for fill in self.fills
            if broker_order_id is None or fill.broker_order_id == broker_order_id
        )
        start = 0
        if page_token is not None:
            matching = tuple(
                index for index, fill in enumerate(rows) if fill.activity_id == page_token
            )
            if len(matching) != 1:
                return ()
            start = matching[0] + 1
        return rows[start : start + page_size]

    def list_positions(self) -> tuple[AlpacaPaperPosition, ...]:
        self.position_calls += 1
        return self.positions

    def clock(self) -> dict[str, object]:
        return {"is_open": True}

    def calendar(self, start: date, end: date) -> list[dict[str, str]]:
        self.calendar_calls += 1
        rows: list[dict[str, str]] = []
        current = start
        while current <= end:
            if current.weekday() < 5:
                rows.append({"date": current.isoformat(), "open": "09:30", "close": "16:00"})
            current += timedelta(days=1)
        return rows

    def close(self) -> None:
        self.closed = True


class Market:
    def __init__(self) -> None:
        self.closed = False
        self.calls = 0
        self.snapshot = AlpacaActivationSnapshot(
            symbol="AAPL",
            feed="iex",
            bid=Decimal("104.90"),
            ask=Decimal("105.10"),
            last_trade=Decimal("105"),
            quote_at=NOW - timedelta(seconds=1),
            trade_at=NOW - timedelta(seconds=1),
            quote_conditions=(),
            trade_conditions=(),
        )

    def activation_snapshot(self, _: str) -> AlpacaActivationSnapshot:
        self.calls += 1
        return self.snapshot

    def close(self) -> None:
        self.closed = True


class Events:
    def __init__(self) -> None:
        self.closed = False
        self.daily_calls = 0
        self.profile_calls = 0
        self.event_calls = 0
        self.daily_results: tuple[dict[str, object], ...] = (
            {
                "t": int(datetime(2026, 9, 1, 4, 0, tzinfo=UTC).timestamp() * 1000),
                "o": 100,
                "h": 103,
                "l": 99,
                "c": 102,
                "v": 100000,
            },
        )
        self.corporate_events: tuple[AlphaVantageEarningsEvent, ...] = ()

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        self.daily_calls += 1
        return MassiveDailyBarsResponse(symbol, "OK", self.daily_results, {})

    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile:
        self.profile_calls += 1
        return MassiveTickerProfile(
            symbol,
            MassiveTickerType.COMMON_STOCK,
            True,
            "stocks",
            "us",
            "USD",
        )

    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[AlphaVantageEarningsEvent, ...]:
        self.event_calls += 1
        return self.corporate_events

    def close(self) -> None:
        self.closed = True


def _source(
    broker: Broker,
    market: Market,
    events: Events,
    emergency: Emergency | None = None,
    *,
    clock: Callable[[], datetime] = lambda: NOW,
    slow_cache: PaperExitSlowFactsCache | None = None,
    action_specific_evidence_enabled: bool = False,
) -> PostgresPaperExitObservationSource:
    return PostgresPaperExitObservationSource(
        object(),  # type: ignore[arg-type]
        broker,  # type: ignore[arg-type]
        market,  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        emergency_state=emergency or Emergency(),
        clock=clock,
        slow_cache=slow_cache,
        action_specific_evidence_enabled=action_specific_evidence_enabled,
    )


def test_typed_exit_source_builds_coherent_entry_protection_market_and_calendar_facts() -> None:
    plan = _plan()
    broker = Broker(plan)
    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=new_paper_exit(plan),
        now=NOW,
    )
    assert facts is not None
    assert facts.observation.holding_day == 2
    assert facts.observation.highest_complete_close == Decimal("102")
    assert facts.observation.confirmed_stop == Decimal("94")
    assert facts.observation.confirmed_protective_quantity == 4
    assert facts.broker_snapshot.position_quantity == 4
    assert facts.broker_snapshot.aggregate_open_sell_quantity == 4
    assert facts.broker_snapshot.recent_orders == broker.orders
    assert facts.broker_snapshot.recent_fills == (broker.fills[-1],)


@pytest.mark.parametrize("age", [None, 8, 24, 120])
@pytest.mark.parametrize("existing_versioned", [False, True])
def test_action_specific_source_prices_sparse_trade_from_fresh_quote_for_mandatory_exit(
    age, existing_versioned,
) -> None:
    """Owner decision 2: a fresh quote replaces a missing/stale last trade."""
    from swing_trading_assistant.execution.exit_evidence import ExitEvidenceAction
    from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            self.calls += 1
            return AlpacaExitSnapshot(
                symbol, "iex", self.snapshot.bid, self.snapshot.ask,
                None if age is None else self.snapshot.last_trade,
                self.snapshot.quote_at, None if age is None else NOW - timedelta(seconds=age),
                (), (),
            )

    plan = _plan()
    market = ExitMarket()
    facts = _source(Broker(plan), market, Events(), Emergency(True),
                    action_specific_evidence_enabled=not existing_versioned).facts_for_exit(
        plan=plan, exit=replace(new_paper_exit(plan),
                              observation_evidence_version=int(existing_versioned)), now=NOW,
    )
    assert facts is not None
    evidence = facts.observation.action_evidence
    assert evidence.action is ExitEvidenceAction.MANDATORY_EXIT
    assert evidence.trade_at == market.snapshot.quote_at
    assert evidence.last_trade == (market.snapshot.bid + market.snapshot.ask) / 2
    assert evidence.validation_codes(NOW) == ()
    assert evidence.trade_current(NOW)
    assert market.calls == 1


@pytest.mark.parametrize("offset", [-6, 1])
def test_action_specific_source_blocks_bad_quote_clock(offset) -> None:
    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            return replace(self.snapshot, quote_at=NOW + timedelta(seconds=offset))

    plan = _plan()
    facts = _source(Broker(plan), ExitMarket(), Events(), Emergency(True),
                    action_specific_evidence_enabled=True).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert isinstance(facts, observation_module.PaperExitRequiredBlockedFacts)


def test_dispatch_refresh_retains_broker_when_quote_unavailable(monkeypatch) -> None:
    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            raise RuntimeError("unavailable")

    plan = _plan()
    broker = Broker(plan)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True, "timestamp": NOW.isoformat()})
    result = _source(broker, ExitMarket(), Events()).refresh_action_facts(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert result is not None
    snapshot, quote = result
    assert snapshot.observed_at == NOW
    assert snapshot.position_quantity == 4
    assert snapshot.complete
    assert quote is None


def test_dispatch_refresh_reports_actual_gap_after_confirmed_cancel(monkeypatch) -> None:
    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            raise RuntimeError("unavailable")

    plan = _plan()
    broker = Broker(plan)
    broker.orders = (broker.orders[0], replace(broker.orders[1], status="canceled"))
    broker.positions = (replace(broker.positions[0], available_quantity=Decimal("4")),)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True, "timestamp": NOW.isoformat()})
    result = _source(broker, ExitMarket(), Events()).refresh_action_facts(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert result is not None
    snapshot, quote = result
    assert snapshot.protective_orders == ()
    assert snapshot.aggregate_open_sell_quantity == 0
    assert snapshot.available_long_quantity == 4
    assert snapshot.recent_orders[-1].status == "canceled"
    assert quote is None


def test_action_source_does_not_restamp_broker_after_market_request() -> None:
    current = [NOW]

    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            current[0] += timedelta(seconds=2)
            return self.snapshot

    plan = _plan()
    facts = _source(Broker(plan), ExitMarket(), Events(), clock=lambda: current[0],
                    action_specific_evidence_enabled=True).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert facts is not None
    assert facts.observation.observed_at == NOW + timedelta(seconds=2)
    assert facts.observation.broker_observed_at == NOW
    assert facts.broker_snapshot.observed_at == NOW
    assert facts.observation.action_evidence.broker_observed_at == NOW


@pytest.mark.parametrize("closed_at", [
    datetime(2026, 9, 2, 20, 0, tzinfo=UTC),
    datetime(2026, 9, 2, 23, 0, tzinfo=UTC),
    datetime(2026, 9, 3, 13, 29, 59, tzinfo=UTC),
])
def test_closed_session_uses_fresh_broker_facts_without_market_polling(
    monkeypatch: pytest.MonkeyPatch, closed_at: datetime,
) -> None:
    plan = _plan()
    broker, market, events = Broker(plan), Market(), Events()
    monkeypatch.setattr(broker, "clock", lambda: {
        "is_open": False, "timestamp": closed_at.isoformat(),
        "next_open": "2026-09-03T13:30:00Z",
    })
    facts = _source(broker, market, events, clock=lambda: closed_at).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=closed_at,
    )
    assert isinstance(facts, PaperExitClosedSessionFacts)
    assert facts.broker_snapshot.position_quantity == 4
    assert facts.confirmed_protective_quantity == 4
    assert facts.confirmed_stop == Decimal("94")
    assert market.calls == events.daily_calls == events.profile_calls == 0


@pytest.mark.parametrize("elapsed", [0.364818, 5.0, 20.0])
def test_closed_collection_starts_before_first_fact_not_at_cycle_start(
    monkeypatch: pytest.MonkeyPatch, elapsed: float,
) -> None:
    import swing_trading_assistant.paper_exit_observation as source_module

    plan = _plan()
    broker, market, events = Broker(plan), Market(), Events()
    cycle = datetime(2026, 9, 2, 20, 0, tzinfo=UTC)
    start = cycle + timedelta(seconds=4.638231)
    completed = start + timedelta(seconds=elapsed)
    wall = [start]
    mono = [100.0]
    emergency = Emergency()
    original_emergency = emergency.emergency_exit_required

    def delayed_first_fact(*, plan: PaperTradePlan, now: datetime) -> bool | None:
        wall[0] = completed
        mono[0] += elapsed
        return original_emergency(plan=plan, now=now)

    monkeypatch.setattr(emergency, "emergency_exit_required", delayed_first_fact)
    monkeypatch.setattr(source_module, "monotonic", lambda: mono[0])
    monkeypatch.setattr(broker, "clock", lambda: {
        "is_open": False, "timestamp": completed.isoformat(),
        "next_open": "2026-09-03T13:30:00Z",
    })
    facts = _source(broker, market, events, emergency, clock=lambda: wall[0]).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=cycle,
    )
    if elapsed < 5:
        assert isinstance(facts, PaperExitClosedSessionFacts)
        assert facts.collection_started_at == start
        assert facts.collection_started_monotonic == 100.0
    else:
        assert facts is None
    assert market.calls == 0


@pytest.mark.parametrize("clock_patch", [
    {"is_open": None}, {"timestamp": None},
    {"timestamp": "2026-09-02T19:59:54Z"},
    {"timestamp": "2026-09-02T20:00:01Z"},
    {"next_open": "2026-09-03T14:30:00Z"},
    {"next_open": "2026-09-02T20:00:00Z"},
])
def test_closed_session_rejects_unknown_stale_or_conflicting_clock(
    monkeypatch: pytest.MonkeyPatch, clock_patch: dict[str, object],
) -> None:
    plan = _plan()
    broker, market = Broker(plan), Market()
    closed_at = datetime(2026, 9, 2, 20, 0, tzinfo=UTC)
    monkeypatch.setattr(broker, "clock", lambda: {
        "is_open": False, "timestamp": closed_at.isoformat(),
        "next_open": "2026-09-03T13:30:00Z", **clock_patch,
    })
    assert _source(broker, market, Events(), clock=lambda: closed_at).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=closed_at,
    ) is None
    assert market.calls == 0


def test_closed_clock_cannot_override_open_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan()
    broker, market = Broker(plan), Market()
    monkeypatch.setattr(broker, "clock", lambda: {
        "is_open": False, "timestamp": NOW.isoformat(),
        "next_open": "2026-09-03T13:30:00Z",
    })
    assert _source(broker, market, Events()).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    ) is None
    assert market.calls == 0


def test_reopening_requires_fresh_market_data_again(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan()
    broker, market = Broker(plan), Market()
    open_at = datetime(2026, 9, 3, 13, 30, tzinfo=UTC)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True})
    events = Events()
    events.daily_results = (*events.daily_results, {
        "t": int(datetime(2026, 9, 2, 4, tzinfo=UTC).timestamp() * 1000),
        "o": 102, "h": 106, "l": 101, "c": 104, "v": 100001,
    })
    assert _source(broker, market, events, clock=lambda: open_at).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=open_at,
    ) is None
    assert market.calls == 1


def test_ps_009_partial_protective_fill_reconciles_net_position_and_remaining_coverage() -> None:
    plan = _plan()
    broker = Broker(plan)
    broker.orders = (
        broker.orders[0],
        replace(
            broker.orders[1],
            filled_quantity=Decimal("1"),
            status="partially_filled",
            filled_at=NOW.isoformat(),
        ),
    )
    broker.fills = (
        broker.fills[0],
        _fill(
            broker_id="protective-order",
            activity_id="protective-fill-1",
            side=PaperOrderSide.SELL,
            quantity="1",
            cumulative="1",
            leaves="3",
            order_status="partially_filled",
        ),
    )
    broker.positions = (
        replace(
            broker.positions[0],
            quantity=Decimal("3"),
            market_value=Decimal("315"),
        ),
    )

    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=new_paper_exit(plan),
        now=NOW,
    )

    assert facts is not None
    assert facts.observation.broker_position_quantity == 3
    assert facts.observation.aggregate_open_sell_quantity == 3
    assert facts.observation.confirmed_protective_quantity == 3
    assert facts.observation.protective_triggered_or_filled
    assert facts.broker_snapshot.position_quantity == 3
    assert facts.broker_snapshot.aggregate_open_sell_quantity == 3
    assert facts.broker_snapshot.protective_orders == (broker.orders[1],)


def test_ps_009_full_protective_fill_reconciles_flat_without_remaining_coverage() -> None:
    plan = _plan()
    broker = Broker(plan)
    broker.orders = (
        broker.orders[0],
        replace(
            broker.orders[1],
            filled_quantity=Decimal("4"),
            status="filled",
            filled_at=NOW.isoformat(),
        ),
    )
    broker.fills = (
        broker.fills[0],
        _fill(
            broker_id="protective-order",
            activity_id="protective-fill-4",
            side=PaperOrderSide.SELL,
            quantity="4",
        ),
    )
    broker.positions = ()

    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=new_paper_exit(plan),
        now=NOW,
    )

    assert facts is not None
    assert facts.observation.broker_position_quantity == 0
    assert facts.observation.aggregate_open_sell_quantity == 0
    assert facts.observation.confirmed_protective_quantity == 0
    assert facts.observation.protective_triggered_or_filled
    assert facts.broker_snapshot.position_quantity == 0
    assert facts.broker_snapshot.aggregate_open_sell_quantity == 0
    assert facts.broker_snapshot.protective_orders == ()


def test_ps_032_prior_plan_terminal_orders_do_not_block_current_exit() -> None:
    plan = _plan()
    broker = Broker(plan)
    prior_entry = replace(
        _order(
            broker_id="prior-entry-order",
            client_id=client_order_id_for(f"paper-entry:{'d' * 64}"),
            side=PaperOrderSide.BUY,
            quantity="2",
            filled="2",
            order_type="limit",
            time_in_force="day",
            status="filled",
            limit="90",
        ),
        submitted_at="2026-08-31T14:00:00+00:00",
        filled_at="2026-08-31T15:00:00+00:00",
    )
    prior_exit = replace(
        _order(
            broker_id="prior-exit-order",
            client_id=client_order_id_for("paper-exit:prior-plan:time-exit"),
            side=PaperOrderSide.SELL,
            quantity="2",
            filled="2",
            order_type="market",
            time_in_force="day",
            status="filled",
        ),
        submitted_at="2026-08-31T15:30:00+00:00",
        filled_at="2026-08-31T16:00:00+00:00",
    )
    broker.orders = (prior_entry, prior_exit, *broker.orders)
    broker.fills = (
        replace(
            _fill(
                broker_id="prior-entry-order",
                activity_id="prior-entry-fill",
                side=PaperOrderSide.BUY,
                quantity="2",
            ),
            transaction_at=datetime(2026, 8, 31, 15, 0, tzinfo=UTC),
        ),
        replace(
            _fill(
                broker_id="prior-exit-order",
                activity_id="prior-exit-fill",
                side=PaperOrderSide.SELL,
                quantity="2",
            ),
            transaction_at=datetime(2026, 8, 31, 16, 0, tzinfo=UTC),
        ),
        broker.fills[0],
    )

    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=new_paper_exit(plan),
        now=NOW,
    )

    assert facts is not None
    assert facts.observation.broker_position_quantity == 4
    assert facts.observation.entry_fills[0].fill_id == "entry-fill"
    # Historical orders remain visible so the supervisor can reject unowned
    # activity, while only current-plan fills cross the persistence boundary.
    assert facts.broker_snapshot.recent_orders == broker.orders
    assert facts.broker_snapshot.recent_fills == (broker.fills[-1],)
    assert broker.fill_requests == [("entry-order", None)]


def test_exact_order_fill_history_paginates_beyond_one_hundred_fills() -> None:
    plan = _plan()
    broker = Broker(plan)
    started = datetime(2026, 9, 1, 14, 0, tzinfo=UTC)
    broker.fills = tuple(
        replace(
            _fill(
                broker_id="entry-order",
                activity_id=f"entry-fill-{index:03d}",
                side=PaperOrderSide.BUY,
                quantity="1",
            ),
            transaction_at=started + timedelta(microseconds=index),
        )
        for index in range(101)
    )

    fills = _complete_order_fill_history(
        broker,
        symbol=plan.symbol,
        broker_order_ids=("entry-order",),
    )

    assert fills == broker.fills
    assert broker.fill_requests == [
        ("entry-order", None),
        ("entry-order", "entry-fill-099"),
    ]


def test_exact_order_fill_history_fails_closed_when_pagination_does_not_advance() -> None:
    plan = _plan()
    broker = Broker(plan)
    broker.fills = tuple(
        _fill(
            broker_id="entry-order",
            activity_id=f"entry-fill-{index:03d}",
            side=PaperOrderSide.BUY,
            quantity="1",
        )
        for index in range(100)
    )

    def stalled_page(**_: object) -> tuple[AlpacaPaperFill, ...]:
        broker.fill_calls += 1
        return broker.fills

    broker.list_fill_activities = stalled_page  # type: ignore[method-assign]

    assert (
        _complete_order_fill_history(
            broker,
            symbol=plan.symbol,
            broker_order_ids=("entry-order",),
        )
        is None
    )
    assert broker.fill_calls == 2


def test_ps_032_terminal_manual_order_is_retained_for_journal_rejection() -> None:
    plan = _plan()
    broker = Broker(plan)
    manual = _order(
        broker_id="manual-canceled-order",
        client_id="manual-order",
        side=PaperOrderSide.SELL,
        quantity="1",
        filled="0",
        order_type="market",
        time_in_force="day",
        status="canceled",
    )
    broker.orders = (*broker.orders, manual)

    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=new_paper_exit(plan),
        now=NOW,
    )

    assert facts is not None
    assert manual in facts.broker_snapshot.recent_orders


def test_ps_032_unscoped_system_order_without_valid_submission_time_fails_closed() -> None:
    plan = _plan()
    broker = Broker(plan)
    broker.orders = (
        *broker.orders,
        replace(
            _order(
                broker_id="unscoped-system-order",
                client_id=client_order_id_for("unscoped-system-order"),
                side=PaperOrderSide.BUY,
                quantity="1",
                filled="0",
                order_type="limit",
                time_in_force="day",
                status="canceled",
                limit="80",
            ),
            submitted_at="not-a-timestamp",
        ),
    )

    assert (
        _source(broker, Market(), Events()).facts_for_exit(
            plan=plan,
            exit=new_paper_exit(plan),
            now=NOW,
        )
        is None
    )


def test_exit_source_classifies_broker_confirmed_first_reduction() -> None:
    plan = _plan()
    base_exit = new_paper_exit(plan)
    pending = replace(
        base_exit,
        phase=PaperExitPhase.FIRST_REDUCTION_PENDING,
        first_reduction_quantity=2,
    )
    reduction_id = _first_reduction_id(plan, pending)
    assert reduction_id is not None
    pending = replace(pending, pending_command_id=reduction_id)
    broker = Broker(plan)
    broker.orders = (
        broker.orders[0],
        replace(broker.orders[1], quantity=Decimal("2")),
        _order(
            broker_id="reduction-order",
            client_id=reduction_id,
            side=PaperOrderSide.SELL,
            quantity="2",
            filled="2",
            order_type="market",
            time_in_force="day",
            status="filled",
        ),
    )
    broker.fills = (
        broker.fills[0],
        _fill(
            broker_id="reduction-order",
            activity_id="reduction-fill",
            side=PaperOrderSide.SELL,
            quantity="2",
        ),
    )
    broker.positions = (replace(broker.positions[0], quantity=Decimal("2")),)
    facts = _source(broker, Market(), Events()).facts_for_exit(
        plan=plan,
        exit=pending,
        now=NOW,
    )
    assert facts is not None
    assert facts.observation.first_reduction_client_order_id == reduction_id
    assert facts.observation.first_reduction_filled_quantity == 2
    assert facts.observation.first_reduction_order_terminal


def test_exit_source_fails_closed_on_saturation_fractional_or_stale_facts() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)

    saturated = Broker(plan)
    saturated.orders = saturated.orders * 250
    assert (
        _source(saturated, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW) is None
    )

    fractional = Broker(plan)
    fractional.positions = (replace(fractional.positions[0], quantity=Decimal("4.5")),)
    assert (
        _source(fractional, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )

    stale_market = Market()
    stale_market.snapshot = replace(stale_market.snapshot, quote_at=NOW - timedelta(seconds=6))
    assert (
        _source(Broker(plan), stale_market, Events()).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )

    # Owner decision 2: only the quote gates; a sparse last trade is quote-priced.
    sparse_trade = Market()
    sparse_trade.snapshot = replace(sparse_trade.snapshot, trade_at=NOW - timedelta(seconds=6))
    priced = _source(Broker(plan), sparse_trade, Events()).facts_for_exit(
        plan=plan, exit=exit, now=NOW,
    )
    assert priced is not None
    assert priced.observation.last_trade_at == sparse_trade.snapshot.quote_at


def test_exit_source_uses_receive_time_after_market_read() -> None:
    plan = _plan()
    market = Market()
    provider_at = NOW + timedelta(seconds=1.9)
    received_at = NOW + timedelta(seconds=2)
    market.snapshot = replace(
        market.snapshot,
        quote_at=provider_at,
        trade_at=provider_at,
    )

    facts = _source(
        Broker(plan),
        market,
        Events(),
        clock=lambda: received_at,
    ).facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW)

    assert facts is not None
    assert facts.observation.observed_at == received_at
    assert facts.observation.broker_observed_at == received_at
    assert facts.broker_snapshot.observed_at == received_at


@pytest.mark.parametrize(
    "provider_offset",
    (timedelta(milliseconds=100), timedelta(seconds=-6)),
)
def test_exit_source_rejects_future_or_stale_market_at_receive_time(
    provider_offset: timedelta,
) -> None:
    plan = _plan()
    market = Market()
    received_at = NOW + timedelta(seconds=2)
    provider_at = received_at + provider_offset
    market.snapshot = replace(
        market.snapshot,
        quote_at=provider_at,
        trade_at=provider_at,
    )

    assert (
        _source(
            Broker(plan),
            market,
            Events(),
            clock=lambda: received_at,
        ).facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW)
        is None
    )


def test_exit_source_rejects_a_snapshot_that_took_too_long_to_assemble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter((100.0, 100.1, 106.0))
    monkeypatch.setattr(observation_module, "monotonic", lambda: next(ticks))
    plan = _plan()
    assert (
        _source(Broker(plan), Market(), Events()).facts_for_exit(
            plan=plan,
            exit=new_paper_exit(plan),
            now=NOW,
        )
        is None
    )


def test_exit_source_rejects_inconsistent_fill_leaves_status_and_order_state() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    bad_leaves = Broker(plan)
    bad_leaves.fills = (replace(bad_leaves.fills[0], leaves_quantity=Decimal("1")),)
    assert (
        _source(bad_leaves, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )

    bad_fill_status = Broker(plan)
    bad_fill_status.fills = (replace(bad_fill_status.fills[0], order_status="partially_filled"),)
    assert (
        _source(bad_fill_status, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )

    bad_order_state = Broker(plan)
    bad_order_state.orders = (replace(bad_order_state.orders[0], status="new"),) + (
        bad_order_state.orders[1],
    )
    assert (
        _source(bad_order_state, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )


def test_exit_source_caches_slow_facts_but_keeps_market_reads_fresh() -> None:
    plan = _plan()
    broker = Broker(plan)
    market = Market()
    events = Events()
    later = NOW + timedelta(seconds=30)
    receive_times = iter((NOW, NOW, NOW, later, later, later))
    source = _source(broker, market, events, clock=lambda: next(receive_times))
    exit = new_paper_exit(plan)

    assert source.facts_for_exit(plan=plan, exit=exit, now=NOW) is not None
    market.snapshot = replace(
        market.snapshot,
        quote_at=later - timedelta(seconds=1),
        trade_at=later - timedelta(seconds=1),
    )
    assert source.facts_for_exit(plan=plan, exit=exit, now=later) is not None
    assert broker.calendar_calls == 1
    assert broker.order_calls == 2
    assert broker.fill_calls == 2
    assert broker.position_calls == 2
    assert market.calls == 2
    assert events.daily_calls == 1
    assert events.profile_calls == 1
    assert events.event_calls == 1


def test_exit_source_refreshes_slow_facts_at_event_decision_boundary() -> None:
    plan = _plan()
    broker = Broker(plan)
    market = Market()
    events = Events()
    exit = new_paper_exit(plan)
    before = datetime(2026, 9, 2, 19, 44, 59, tzinfo=UTC)
    boundary = before + timedelta(seconds=1)
    receive_times = iter((before, before, before, boundary, boundary, boundary))
    source = _source(broker, market, events, clock=lambda: next(receive_times))
    market.snapshot = replace(
        market.snapshot,
        quote_at=before - timedelta(seconds=1),
        trade_at=before - timedelta(seconds=1),
    )
    assert source.facts_for_exit(plan=plan, exit=exit, now=before) is not None

    market.snapshot = replace(
        market.snapshot,
        quote_at=boundary - timedelta(seconds=1),
        trade_at=boundary - timedelta(seconds=1),
    )
    assert source.facts_for_exit(plan=plan, exit=exit, now=boundary) is not None
    assert broker.calendar_calls == 2
    assert events.daily_calls == 2
    assert events.profile_calls == 2
    assert events.event_calls == 2


def test_exit_source_refreshes_at_new_complete_close_and_never_uses_expired_cache() -> None:
    plan = _plan()
    broker = Broker(plan)
    market = Market()
    events = Events()
    events.daily_results = (
        *events.daily_results,
        {
            "t": int(datetime(2026, 9, 2, 4, 0, tzinfo=UTC).timestamp() * 1000),
            "o": 102,
            "h": 106,
            "l": 101,
            "c": 104,
            "v": 100001,
        },
    )
    exit = new_paper_exit(plan)
    before = datetime(2026, 9, 2, 20, 19, 59, tzinfo=UTC)
    boundary = before + timedelta(seconds=1)
    expired = boundary + timedelta(minutes=5)
    receive_times = iter((
        before, before, before, boundary, boundary, boundary, expired, expired, expired,
    ))
    source = _source(broker, market, events, clock=lambda: next(receive_times))
    market.snapshot = replace(
        market.snapshot,
        quote_at=before - timedelta(seconds=1),
        trade_at=before - timedelta(seconds=1),
    )
    first = source.facts_for_exit(plan=plan, exit=exit, now=before)
    assert first is not None
    assert first.observation.highest_complete_close == Decimal("102")

    market.snapshot = replace(
        market.snapshot,
        quote_at=boundary - timedelta(seconds=1),
        trade_at=boundary - timedelta(seconds=1),
    )
    second = source.facts_for_exit(plan=plan, exit=exit, now=boundary)
    assert second is not None
    assert second.observation.highest_complete_close == Decimal("104")
    assert broker.calendar_calls == 2
    assert events.daily_calls == 2

    market.snapshot = replace(
        market.snapshot,
        quote_at=expired - timedelta(seconds=1),
        trade_at=expired - timedelta(seconds=1),
    )
    events.daily_results = ()
    assert source.facts_for_exit(plan=plan, exit=exit, now=expired) is None
    assert events.daily_calls == 3


def test_exit_source_rejects_unknown_open_order_incomplete_bar_and_uncertain_event() -> None:
    plan = _plan()
    exit = new_paper_exit(plan)
    unknown = Broker(plan)
    unknown.orders = (
        *unknown.orders,
        _order(
            broker_id="manual-order",
            client_id="manual-order",
            side=PaperOrderSide.SELL,
            quantity="1",
            filled="0",
            order_type="market",
            time_in_force="day",
            status="new",
        ),
    )
    assert (
        _source(unknown, Market(), Events()).facts_for_exit(plan=plan, exit=exit, now=NOW) is None
    )

    missing_bar = Events()
    missing_bar.daily_results = ()
    assert (
        _source(Broker(plan), Market(), missing_bar).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )

    uncertain = Events()
    uncertain.corporate_events = (
        AlphaVantageEarningsEvent("WRONG", date(2026, 9, 3)),  # type: ignore[assignment]
    )
    assert (
        _source(Broker(plan), Market(), uncertain).facts_for_exit(plan=plan, exit=exit, now=NOW)
        is None
    )
    assert (
        _source(Broker(plan), Market(), Events(), Emergency(None)).facts_for_exit(
            plan=plan, exit=exit, now=NOW
        )
        is None
    )


def test_emergency_breaker_defaults_closed_and_persists_latest_valid_state() -> None:
    plan = _plan()
    empty = PostgresEmergencyExitStateSource(
        _EmergencyFactory(())  # type: ignore[arg-type]
    )
    assert empty.emergency_exit_required(plan=plan, now=NOW) is False

    valid_rows = (_breaker_row(1, "CLOSED"), _breaker_row(2, "OPEN"))
    source = PostgresEmergencyExitStateSource(
        _EmergencyFactory(valid_rows)  # type: ignore[arg-type]
    )
    assert source.emergency_exit_required(plan=plan, now=NOW) is True


def test_emergency_breaker_rejects_invalid_transition_or_future_event() -> None:
    plan = _plan()
    invalid = PostgresEmergencyExitStateSource(
        _EmergencyFactory(  # type: ignore[arg-type]
            (_breaker_row(1, "CLOSED"), _breaker_row(2, "HALF_OPEN"))
        )
    )
    assert invalid.emergency_exit_required(plan=plan, now=NOW) is None

    future = PostgresEmergencyExitStateSource(
        _EmergencyFactory(  # type: ignore[arg-type]
            (_breaker_row(1, "CLOSED", occurred_at=NOW + timedelta(seconds=1)),)
        )
    )
    assert future.emergency_exit_required(plan=plan, now=NOW) is None


def test_ps_031_default_factory_reuses_only_slow_facts_across_runtime_lifetimes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan()
    later = NOW + timedelta(seconds=30)
    receive_times = iter((NOW, NOW, NOW, later, later, later))
    monkeypatch.setattr(observation_module, "_utc_now", lambda: next(receive_times))
    brokers: list[Broker] = []
    markets: list[Market] = []
    events: list[Events] = []
    earnings_clients: list[Events] = []

    def session_builder(_: Settings) -> _EmergencyFactory:
        return _EmergencyFactory(())

    def candidate_builder(_: object) -> object:
        return object()

    def alpaca_builder(*_: object, **__: object) -> Broker:
        client = Broker(plan)
        brokers.append(client)
        return client

    def market_builder(*_: object, **__: object) -> Market:
        client = Market()
        markets.append(client)
        return client

    def massive_builder(*_: object, **__: object) -> Events:
        client = Events()
        events.append(client)
        return client

    def alpha_builder(*_: object, **__: object) -> Events:
        client = Events()
        earnings_clients.append(client)
        return client

    paper_factory = PostgresPaperRuntimeFactory(
        candidate_database_builder=candidate_builder,  # type: ignore[arg-type]
        session_factory_builder=session_builder,  # type: ignore[arg-type]
        alpaca_builder=alpaca_builder,  # type: ignore[arg-type]
        market_data_builder=market_builder,  # type: ignore[arg-type]
        massive_builder=massive_builder,  # type: ignore[arg-type]
        alpha_vantage_builder=alpha_builder,  # type: ignore[arg-type]
    )
    factory_constructions = 0

    def paper_factory_builder() -> PostgresPaperRuntimeFactory:
        nonlocal factory_constructions
        factory_constructions += 1
        return paper_factory

    monkeypatch.setattr(
        "swing_trading_assistant.paper_worker_runtime.PostgresPaperRuntimeFactory",
        paper_factory_builder,
    )
    default_factory = DefaultWorkerRuntimeFactory(env={})
    settings = Settings(
        app_env="paper",
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
        massive_api_key="configured",
        alpha_vantage_api_key="configured",
        alpaca_paper_api_key="configured",
        alpaca_paper_api_secret="configured",
    )
    exit = new_paper_exit(plan)

    first_runtime = default_factory.create_paper(
        settings,
        order_submission_enabled=True,
    )
    assert first_runtime.exit_observations is not None
    assert (
        first_runtime.exit_observations.facts_for_exit(
            plan=plan,
            exit=exit,
            now=NOW,
        )
        is not None
    )
    first_runtime.close()

    assert brokers[0].closed and markets[0].closed and events[0].closed
    assert earnings_clients[0].closed
    second_runtime = default_factory.create_paper(
        settings,
        order_submission_enabled=True,
    )
    assert brokers[1] is not brokers[0]
    assert markets[1] is not markets[0]
    assert events[1] is not events[0]
    assert not brokers[1].closed and not markets[1].closed and not events[1].closed
    assert not earnings_clients[1].closed
    markets[1].snapshot = replace(
        markets[1].snapshot,
        quote_at=later - timedelta(seconds=1),
        trade_at=later - timedelta(seconds=1),
    )
    assert second_runtime.exit_observations is not None
    assert (
        second_runtime.exit_observations.facts_for_exit(
            plan=plan,
            exit=exit,
            now=later,
        )
        is not None
    )

    assert brokers[0].calendar_calls == 1
    assert brokers[1].calendar_calls == 0
    assert events[0].daily_calls == events[0].profile_calls == 1
    assert earnings_clients[0].event_calls == 1
    assert events[1].daily_calls == events[1].profile_calls == 0
    assert earnings_clients[1].event_calls == 0
    assert brokers[1].order_calls == brokers[1].fill_calls == brokers[1].position_calls == 1
    assert markets[1].calls == 1
    second_runtime.close()
    assert brokers[1].closed and markets[1].closed and events[1].closed
    assert earnings_clients[1].closed
    assert factory_constructions == 1
    # The production factory exposes the typed closed branch without requiring
    # a market/event client call or manufacturing a current-price observation.
    closed_at = datetime(2026, 9, 2, 20, 0, tzinfo=UTC)
    monkeypatch.setattr(observation_module, "_utc_now", lambda: closed_at)
    third_runtime = default_factory.create_paper(settings, order_submission_enabled=True)
    monkeypatch.setattr(brokers[2], "clock", lambda: {
        "is_open": False, "timestamp": closed_at.isoformat(),
        "next_open": "2026-09-03T13:30:00Z",
    })
    assert third_runtime.exit_observations is not None
    closed_facts = third_runtime.exit_observations.facts_for_exit(
        plan=plan, exit=exit, now=closed_at,
    )
    assert isinstance(closed_facts, PaperExitClosedSessionFacts)
    assert markets[2].calls == events[2].daily_calls == earnings_clients[2].event_calls == 0
    third_runtime.close()


def test_ps_066_cold_slow_fact_refresh_precedes_market_read_without_relaxing_freshness() -> None:
    plan = _plan()
    times = [NOW]

    class SlowEvents(Events):
        def daily_bars_response(self, symbol, start, end):
            times[0] += timedelta(seconds=3)
            return super().daily_bars_response(symbol, start, end)

    class TimedMarket(Market):
        def activation_snapshot(self, symbol):
            self.snapshot = replace(
                self.snapshot, quote_at=times[0] - timedelta(seconds=3),
                trade_at=times[0] - timedelta(seconds=3),
            )
            return super().activation_snapshot(symbol)

    market = TimedMarket()
    facts = _source(Broker(plan), market, SlowEvents(), clock=lambda: times[0]).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert facts is not None
    assert facts.observation.observed_at == NOW + timedelta(seconds=3)
    assert facts.observation.last_trade_at == NOW
    assert market.calls == 1


@pytest.mark.parametrize('failure', [None, 'quote_stale', 'bad_conditions', 'unknown_feed',
                                    'trade_future', 'trade_too_old', 'event_unknown'])
def test_ps_069_collector_prices_sparse_trade_from_fresh_quote(failure):
    """Owner decision 2 (2026-09-27) supersedes the ADR0027 stale-trade path.

    A fresh quote's midpoint and source timestamp replace a stale, future-dated or
    malformed last trade; quote staleness, feed and event failures still fail closed.
    """
    from swing_trading_assistant.execution import apply_exit_observation
    from swing_trading_assistant.worker import PaperExitDegradedFacts

    plan = _plan()
    broker, market, events = Broker(plan), Market(), Events()
    fresh = _source(broker, market, events).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert fresh is not None
    exit = apply_exit_observation(new_paper_exit(plan), plan, fresh.observation).exit
    assert exit.phase is PaperExitPhase.INITIAL_PROTECTION
    at = NOW + timedelta(seconds=1)
    trade_at = at - timedelta(seconds=10)
    market.snapshot = replace(market.snapshot, quote_at=at, trade_at=trade_at)
    if failure == 'quote_stale':
        market.snapshot = replace(market.snapshot, quote_at=at - timedelta(seconds=6))
    elif failure == 'bad_conditions':
        market.snapshot = replace(market.snapshot, trade_conditions=('',))
    elif failure == 'unknown_feed':
        market.snapshot = replace(market.snapshot, feed='unknown')
    elif failure == 'trade_future':
        market.snapshot = replace(market.snapshot, trade_at=at + timedelta(seconds=1))
    elif failure == 'trade_too_old':
        market.snapshot = replace(market.snapshot, trade_at=at - timedelta(seconds=61))
    elif failure == 'event_unknown':
        events.earnings_events = lambda *args, **kwargs: None
    facts = _source(broker, market, events, clock=lambda: at).facts_for_exit(
        plan=plan, exit=exit, now=at,
    )
    if failure in {'quote_stale', 'unknown_feed', 'event_unknown'}:
        assert facts is None
    else:
        assert facts is not None
        assert not isinstance(facts, PaperExitDegradedFacts)
        assert facts.observation.market_snapshot_current
        assert facts.observation.last_trade_at == at
        assert facts.observation.last_trade == (
            market.snapshot.bid + market.snapshot.ask) / 2
        assert facts.observation.confirmed_protective_quantity == 4
        assert facts.observation.confirmed_stop == Decimal('94')
        assert exit.last_observed_at == NOW


def test_shared_slow_cache_keeps_each_holdings_facts_without_caching_market() -> None:
    cache = PaperExitSlowFactsCache()
    received_at = NOW
    sources = []
    for symbol in ("AAPL", "MSFT", "XOM"):
        plan = replace(_plan(), symbol=symbol)
        broker = Broker(plan)
        broker.orders = tuple(replace(row, symbol=symbol) for row in broker.orders)
        broker.fills = tuple(replace(row, symbol=symbol) for row in broker.fills)
        broker.positions = tuple(replace(row, symbol=symbol) for row in broker.positions)
        market = Market()
        market.snapshot = replace(market.snapshot, symbol=symbol)
        events = Events()
        source = _source(
            broker, market, events, clock=lambda: received_at, slow_cache=cache,
        )
        sources.append((plan, broker, market, events, source))
    for received_at in (NOW, NOW + timedelta(seconds=30)):
        for plan, _broker, market, _events, source in sources:
            market.snapshot = replace(
                market.snapshot, quote_at=received_at, trade_at=received_at,
            )
            facts = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=received_at)
            assert facts is not None
            assert facts.observation.last_trade_at == received_at
    for plan, broker, market, events, source in sources:
        cached_facts = source.facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=received_at,
        )
        cold_broker, cold_market, cold_events = Broker(plan), Market(), Events()
        cold_broker.orders, cold_broker.fills, cold_broker.positions = (
            broker.orders, broker.fills, broker.positions,
        )
        cold_market.snapshot = market.snapshot
        cold_source = _source(cold_broker, cold_market, cold_events, clock=lambda: received_at)
        cold_facts = cold_source.facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=received_at,
        )
        assert cached_facts.observation == cold_facts.observation
        assert cached_facts.broker_snapshot == cold_facts.broker_snapshot
        assert cached_facts.events_valid_until <= cold_facts.events_valid_until
        assert broker.calendar_calls == 1
        assert events.daily_calls == events.profile_calls == events.event_calls == 1
        assert market.calls == broker.order_calls == broker.fill_calls == broker.position_calls == 3
    received_at += timedelta(seconds=30)
    plan, broker, market, events, source = sources[0]
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=received_at) is None
    assert market.calls == 4  # Original market timestamps cannot be refreshed by the cache.


def test_slow_cache_keeps_original_expiry_and_exact_keys() -> None:
    cache = PaperExitSlowFactsCache()
    key = observation_module._SlowFactsKey("AAPL", NOW.date(), NOW.date(), NOW.date())
    value = observation_module._SlowFacts(
        (), None, None, False, NOW, NOW + timedelta(seconds=30),
    )
    cache.replace(key, value)
    for different in (
        replace(key, symbol="MSFT"),
        replace(key, calendar_start=NOW.date() - timedelta(days=1)),
        replace(key, calendar_end=NOW.date() + timedelta(days=1)),
        replace(key, entry_session=None),
    ):
        assert cache.current(different, NOW) is None
    assert cache.current(key, NOW - timedelta(microseconds=1)) is None
    assert cache.current(key, NOW + timedelta(seconds=29)) is value
    assert value.refreshed_at == NOW
    assert value.expires_at == NOW + timedelta(seconds=30)
    assert cache.current(key, value.expires_at) is None


def test_slow_cache_capacity_evicts_least_recently_used_without_cross_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(PaperExitSlowFactsCache, "MAX_ENTRIES", 2)
    cache = PaperExitSlowFactsCache()
    keys = [observation_module._SlowFactsKey(s, NOW.date(), NOW.date(), None)
            for s in ("AAPL", "MSFT", "XOM")]
    value = observation_module._SlowFacts(
        (), None, None, False, NOW, NOW + timedelta(seconds=30),
    )
    cache.replace(keys[0], value)
    cache.replace(keys[1], value)
    assert cache.current(keys[0], NOW) is value
    cache.replace(keys[2], value)
    assert cache.current(keys[1], NOW) is None
    assert cache.current(keys[0], NOW) is value
    assert cache.current(keys[2], NOW) is value


@pytest.mark.parametrize("results", ((), ({"t": "invalid"},)))
def test_expired_slow_cache_cannot_mask_missing_or_malformed_refresh(
    results: tuple[dict[str, object], ...],
) -> None:
    plan = _plan()
    received_at = NOW
    broker, market, events = Broker(plan), Market(), Events()
    source = _source(broker, market, events, clock=lambda: received_at)
    exit = new_paper_exit(plan)
    assert source.facts_for_exit(plan=plan, exit=exit, now=received_at) is not None
    received_at += timedelta(minutes=5)
    market.snapshot = replace(market.snapshot, quote_at=received_at, trade_at=received_at)
    events.daily_results = results
    assert source.facts_for_exit(plan=plan, exit=exit, now=received_at) is None
    assert broker.calendar_calls == 2


def _sparse_exit_snapshot(bid: str, ask: str):
    from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

    return AlpacaExitSnapshot(
        "AAPL", "iex", Decimal(bid), Decimal(ask), Decimal("48.00"),
        NOW - timedelta(seconds=1), NOW - timedelta(minutes=10), (), (),
    )


def test_nb1_wide_spread_midpoint_never_prices_first_target() -> None:
    """A stale trade plus a wide quote (> 0.25% of mid) may not trade at the midpoint."""
    target = Decimal("50.80")
    wide = observation_module._quote_priced(_sparse_exit_snapshot("49.00", "53.00"), NOW)
    # Midpoint 51.00 would clear the target; the executable bid does not.
    assert wide.last_trade == Decimal("49.00") < target
    assert wide.trade_at == wide.quote_at
    assert observation_module._exit_trade_is_current(wide, NOW)
    assert observation_module._exit_quote_is_current(wide, "AAPL", NOW)

    tight = observation_module._quote_priced(_sparse_exit_snapshot("50.90", "51.00"), NOW)
    assert tight.last_trade == Decimal("50.95") >= target
    assert tight.trade_at == tight.quote_at


def test_nb1_wide_spread_blocks_first_reduction_but_tight_spread_fires() -> None:
    from swing_trading_assistant.brokers import client_order_id_for
    from swing_trading_assistant.execution import (
        EntryFillFact,
        EntryIntentStatus,
        PaperExitCommandKind,
        apply_exit_observation,
    )
    from swing_trading_assistant.execution.paper_exit import ExitObservation

    plan = _plan()
    fills = (EntryFillFact("fill-1", 4, Decimal("100"), NOW - timedelta(hours=20)),)

    def observe(last_trade: Decimal, at: datetime) -> ExitObservation:
        return ExitObservation(
            setup_key=plan.setup_key, plan_decision_hash=plan.decision_hash, symbol=plan.symbol,
            observed_at=at, broker_observed_at=at - timedelta(seconds=1),
            broker_snapshot_complete=True, event_snapshot_current=True,
            market_snapshot_current=True, regular_session_open=True,
            entry_client_order_id=client_order_id_for(f"paper-entry:{plan.decision_hash}"),
            entry_intent_status=EntryIntentStatus.FILLED, entry_fills=fills,
            broker_position_quantity=4, broker_available_long_quantity=0,
            aggregate_open_sell_quantity=4, confirmed_protective_quantity=4,
            confirmed_stop=Decimal("94"), protective_triggered_or_filled=False,
            emergency_exit_required=False, mandatory_event_exit_due=False, holding_day=1,
            last_trade=last_trade, last_trade_at=at - timedelta(seconds=1),
            highest_complete_close=Decimal("100"),
            highest_complete_close_at=at - timedelta(hours=18),
            first_reduction_filled_quantity=0, first_reduction_client_order_id=None,
            first_reduction_order_terminal=False, runner_stop_client_order_id=None,
            runner_stop_order_terminal=False, full_exit_client_order_id=None,
            full_exit_order_terminal=False,
        )

    frozen = apply_exit_observation(new_paper_exit(plan), plan, observe(Decimal("100"), NOW))
    assert frozen.exit.phase is PaperExitPhase.INITIAL_PROTECTION
    target = frozen.exit.first_target
    assert target is not None
    later = NOW + timedelta(seconds=2)

    def priced(bid: Decimal, ask: Decimal) -> Decimal:
        from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

        snap = observation_module._quote_priced(AlpacaExitSnapshot(
            "AAPL", "iex", bid, ask, Decimal("100"), later - timedelta(seconds=1),
            later - timedelta(minutes=10), (), (),
        ), later)
        assert snap.last_trade is not None
        return snap.last_trade

    wide = apply_exit_observation(
        frozen.exit, plan,
        observe(priced(target - Decimal("1.80"), target + Decimal("2.20")), later),
    )
    assert wide.commands == ()
    assert wide.exit.phase is PaperExitPhase.INITIAL_PROTECTION

    tight = apply_exit_observation(
        frozen.exit, plan,
        observe(priced(target + Decimal("0.05"), target + Decimal("0.15")), later),
    )
    assert tight.commands[0].kind is PaperExitCommandKind.FIRST_REDUCTION
